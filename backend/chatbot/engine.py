import os
import re
import urllib.request
import urllib.parse
import json
from typing import Dict, List, Optional
from dotenv import load_dotenv
from tavily import AsyncTavilyClient
from backend.database.knowledge import DiseaseKnowledge
from backend.ml.predict import DiseasePredictor

load_dotenv()

COLLOQUIAL_SYMPTOM_MAP = {
    # Diarrhea / Loose motions
    r"\b(loose\s*motion[s]?|loose\s*stool[s]?|watery\s*stool[s]?|watery\s*poop|diarrh[oe]ea|the\s*runs|frequent\s*motions|runny\s*stools?)\b": ["diarrhea"],
    # Vomiting / Nausea
    r"\b(puk(?:ing|ed|e)|throw(?:ing)?\s*up|threw\s*up|vomit(?:ing|ed|s)?)\b": ["vomiting"],
    r"\b(nause(?:ous|ated|a)|feel(?:ing)?\s*sick|queasy|gagging)\b": ["nausea"],
    # Headaches / Migraine
    r"\b(sharp\s*(?:dot\s*)?brain|sharp\s*head\s*pain|splitting\s*head(?:ache)?|throbbing\s*head(?:ache)?|head\s*pain|head\s*hurts|migraine|headache|frontal\s*headache)\b": ["headache", "frontal headache"],
    # Abdominal / Stomach
    r"\b(belly\s*ache|tummy\s*ache|stomach\s*ache|stomach\s*pain|belly\s*pain|gut\s*pain|stomach\s*cramps?|abdominal\s*cramps?|abdominal\s*pain)\b": ["sharp abdominal pain", "stomach bloating"],
    # Fever / Chills
    r"\b(fever(?:ish)?|high\s*temp(?:erature)?|chills|shivering|burning\s*up|hot\s*and\s*cold)\b": ["fever"],
    # Chest / Cardio
    r"\b(chest\s*pain|sharp\s*chest\s*pain|pain\s*in\s*chest|chest\s*hurts|stabbing\s*chest\s*pain)\b": ["sharp chest pain"],
    r"\b(chest\s*tightness|tight\s*chest|pressure\s*in\s*chest|heavy\s*chest)\b": ["chest tightness"],
    r"\b(palpitation[s]?|heart\s*racing|rapid\s*heartbeat|fluttering\s*heart)\b": ["palpitations"],
    # Respiratory
    r"\b(short(?:ness)?\s*of\s*breath|can(?:'?t|not)\s*breathe|breathless(?:ness)?|hard\s*to\s*breathe|gasping|dyspnea)\b": ["shortness of breath"],
    r"\b(cough(?:ing)?|hacking\s*cough|dry\s*cough)\b": ["cough"],
    r"\b(phlegm|cough(?:ing)?\s*up\s*mucus|coughing\s*up\s*sputum)\b": ["coughing up sputum"],
    # Neurological / Sensory
    r"\b(dizz(?:y|iness)|lightheaded(?:ness)?|room\s*spinning|vertigo|woozy)\b": ["dizziness"],
    r"\b(insomnia|can(?:'?t|not)\s*sleep|sleepless(?:ness)?)\b": ["insomnia"],
    r"\b(fatigue|tired(?:ness)?|exhaust(?:ed|ion)|no\s*energy|weakness)\b": ["fatigue"],
    # ENT / Upper respiratory
    r"\b(sore\s*throat|throat\s*hurts?|pain\s*swallowing|scratchy\s*throat)\b": ["sore throat"],
    r"\b(runny\s*nose|blocked\s*nose|stuffy\s*nose|sneezing|congestion)\b": ["coryza"],
    # Musculoskeletal
    r"\b(back\s*pain|backache|lower\s*back\s*pain|low\s*back\s*pain)\b": ["back pain", "low back pain"],
    r"\b(joint\s*pain|knees?\s*hurts?|stiff\s*joints?|swollen\s*joints?)\b": ["joint pain"],
    # Dermatological
    r"\b(rash|skin\s*rash|itchy\s*skin|hives|spots\s*on\s*skin)\b": ["skin rash"],
    # GI / Acid
    r"\b(heartburn|acid\s*reflux|gerd|burning\s*throat|sour\s*burps?)\b": ["heartburn"],
}

class MedicalSearchChatEngine:
    def __init__(self, knowledge: DiseaseKnowledge, predictor: DiseasePredictor):
        self.knowledge = knowledge
        self.predictor = predictor

    def _extract_symptoms(self, text: str) -> List[str]:
        clean = re.sub(r"[^a-zA-Z0-9\s]", " ", text.lower())
        matched = []
        
        # 1. Check colloquial mappings first
        for pattern, sym_list in COLLOQUIAL_SYMPTOM_MAP.items():
            if re.search(pattern, clean, re.IGNORECASE):
                for s in sym_list:
                    if s in self.predictor.features and s not in matched:
                        matched.append(s)

        # 2. Check exact feature names
        for f in self.predictor.features:
            f_norm = f.replace("_", " ").lower()
            if len(f_norm) > 3 and re.search(rf"\b{re.escape(f_norm)}\b", clean):
                if f not in matched:
                    matched.append(f)

        return matched

    async def _search_tavily(self, query: str) -> Optional[Dict]:
        load_dotenv(override=True)
        api_key = os.getenv("TAVILY_API_KEY", "").strip()
        if not api_key:
            return None
        try:
            client = AsyncTavilyClient(api_key=api_key)
            data = await client.search(query=f"{query} medical clinical health diagnosis", search_depth="basic", include_answer="advanced", max_results=4)
            results = data.get("results", [])
            citations = [{"title": r.get("title", "Medical Source"), "url": r.get("url", "")} for r in results if r.get("url")]
            answer = (data.get("answer") or (results[0].get("content", "") if results else "")).strip()
            if answer:
                return {"answer": answer, "citations": citations[:4]}
        except Exception:
            return None
        return None

    def _fallback_medical_search(self, query: str, primary_condition: Optional[str] = None) -> Dict:
        """Robust zero-dependency search fallback using Wikipedia Medical & DuckDuckGo APIs"""
        search_term = primary_condition or query
        answer_text = ""
        citations = []

        # 1. Search Wikipedia Medical Summary
        try:
            wiki_term = search_term.split("(")[0].strip().replace(" ", "_")
            url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(wiki_term)}"
            req = urllib.request.Request(url, headers={"User-Agent": "MeDFL-Clinical-AI/2.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode())
                extract = data.get("extract")
                if extract:
                    answer_text = extract
                    citations.append({"title": f"Wikipedia Medical: {data.get('title', wiki_term)}", "url": data.get("content_urls", {}).get("desktop", {}).get("page", f"https://en.wikipedia.org/wiki/{wiki_term}")})
        except Exception:
            pass

        # 2. DuckDuckGo Abstract Fallback if needed
        if not answer_text:
            try:
                ddg_url = f"https://api.duckduckgo.com/?q={urllib.parse.quote(search_term + ' medical condition')}&format=json&no_html=1&skip_disambig=1"
                req = urllib.request.Request(ddg_url, headers={"User-Agent": "MeDFL-Clinical-AI/2.0"})
                with urllib.request.urlopen(req, timeout=4) as resp:
                    ddg_data = json.loads(resp.read().decode())
                    if ddg_data.get("Abstract"):
                        answer_text = ddg_data.get("Abstract")
                        citations.append({"title": f"Medical Reference: {search_term.title()}", "url": ddg_data.get("AbstractURL", "https://duckduckgo.com")})
            except Exception:
                pass

        return {"answer": answer_text, "citations": citations}

    async def query(self, message: str, session_symptoms: Optional[List[str]] = None) -> Dict:
        session_symptoms = list(session_symptoms or [])
        newly = self._extract_symptoms(message)
        
        # If the user specifically entered new symptoms in this chat message,
        # prioritize them directly for the prediction so old unrelated symptoms
        # (e.g. from previous brain map clicks) don't distort the diagnosis!
        active_symptoms = newly if newly else session_symptoms
        combined_symptoms = list(dict.fromkeys(active_symptoms))

        pred, kb_info = None, None
        if combined_symptoms:
            try:
                pred = self.predictor.predict(combined_symptoms)
                kb_info = self.knowledge.get_disease_info(pred["predicted_disease"])
            except Exception:
                pass

        # 1. Try Tavily Live Search
        tavily_res = await self._search_tavily(message)
        if tavily_res and tavily_res["answer"]:
            return {
                "mode": "tavily_medical_search",
                "detected_symptoms": combined_symptoms,
                "newly_extracted": newly,
                "prediction": pred,
                "clinical_profile": kb_info,
                "citations": tavily_res["citations"],
                "answer": tavily_res["answer"],
            }

        # 2. If symptoms detected and condition predicted, generate rich clinical answer
        if pred:
            top_cond = pred["predicted_disease"]
            conf = pred["confidence"]
            top_3_str = ", ".join([f"{t['disease']} ({t['confidence']}%)" for t in pred["top_3"]])
            
            # Fetch search engine fallback explanation
            search_data = self._fallback_medical_search(message, top_cond)
            
            explanation = ""
            if kb_info and kb_info.get("description"):
                explanation = kb_info["description"]
            elif search_data.get("answer"):
                explanation = search_data["answer"]
            else:
                explanation = f"{top_cond} is a clinical diagnosis consistent with the observed symptom presentation ({', '.join(combined_symptoms)})."

            # Add treatment & precautions advice from knowledge base if available
            advice = ""
            if kb_info:
                if kb_info.get("precautions"):
                    advice += f" **Key Clinical Steps:** " + "; ".join(kb_info["precautions"][:3]) + "."
                if kb_info.get("medications"):
                    advice += f" **Common Management:** " + ", ".join(kb_info["medications"][:3]) + "."

            full_answer = f"Top predicted condition: **{top_cond}** ({conf}% confidence). {explanation}{advice}"
            
            citations = search_data.get("citations", [])
            if not citations:
                citations = [
                    {"title": f"Clinical Profile: {top_cond}", "url": f"https://en.wikipedia.org/wiki/{urllib.parse.quote(top_cond.replace(' ', '_'))}"},
                    {"title": "WHO Clinical Guidelines", "url": "https://www.who.int/health-topics"},
                ]

            return {
                "mode": "symptom_diagnosis",
                "detected_symptoms": combined_symptoms,
                "newly_extracted": newly,
                "prediction": pred,
                "clinical_profile": kb_info,
                "citations": citations,
                "answer": full_answer,
            }

        # 3. Direct Disease Knowledge Base Search
        for d in self.knowledge.list_diseases():
            if d.lower() in message.lower():
                info = self.knowledge.get_disease_info(d)
                if info:
                    return {
                        "mode": "knowledge_base",
                        "detected_symptoms": combined_symptoms,
                        "clinical_profile": info,
                        "answer": f"**{info['disease']}**: {info['description']}",
                        "citations": [{"title": f"MeDFL Knowledge Base: {info['disease']}", "url": "https://pubmed.ncbi.nlm.nih.gov/"}],
                    }

        # 4. General Live Medical Search Fallback
        search_data = self._fallback_medical_search(message)
        if search_data.get("answer"):
            return {
                "mode": "medical_search",
                "detected_symptoms": combined_symptoms,
                "answer": search_data["answer"],
                "citations": search_data.get("citations", []),
            }

        return {
            "mode": "general_guidance",
            "detected_symptoms": combined_symptoms,
            "answer": "Describe what you are feeling in everyday words (e.g. 'I have loose motion and stomach cramps' or 'sharp pain in my chest') and MedSearch AI will identify the symptoms, run clinical differential ranking, and explain potential causes.",
        }
