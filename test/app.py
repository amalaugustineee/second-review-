from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import tempfile
import os
import json
import threading
from icalendar import Calendar, Event, vText
import uuid
from datetime import datetime, timedelta, date

# ---------- BACKGROUND JOB STORE ----------
# Holds analysis jobs: {job_id: {"status": "processing"|"done"|"failed", "result": {...}, "error": str}}
_jobs: dict = {}
_jobs_lock = threading.Lock()

def _create_job() -> str:
    """Create a new job entry and return its ID."""
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"status": "processing", "result": None, "error": None, "created_at": datetime.utcnow().isoformat()}
    return job_id

def _finish_job(job_id: str, result: dict):
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["result"] = result

def _fail_job(job_id: str, error: str):
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["error"] = error

import chromadb
import chromadb.utils.embedding_functions as embedding_functions
from pypdf import PdfReader
import io

# Local LLM (replaces Google Gemini)
from llm_local import llm_generate
from dotenv import load_dotenv
load_dotenv("../.env")

from prescription_read import analyze_prescription
from hrisk import analyze_labreport
from dietplan import extract_text_from_image, generate_diet_plan

# Database imports
from sqlmodel import Session, select, SQLModel
from database import create_db_and_tables, get_session
from models import HealthReport, TestResult, Prescription, PrescriptionMedicine, DietPlan
from fastapi import Depends
from typing import List

app = FastAPI(
    title="Medical Intelligence API",
    description=(
        "Unified API providing:\n"
        "1️⃣ Prescription text extraction → JSON of medicines/dosage\n"
        "2️⃣ Lab report analysis → Health-risk + PubMed enrichment\n"
        "3️⃣ Personalized diet planning → Region/condition-aware meal plan"
    ),
    version="2.0.0"
)

@app.on_event("startup")
def on_startup():
    create_db_and_tables()

# --- Initialize ChromaDB for Local RAG ---
chroma_client = chromadb.PersistentClient(path="./chroma_db")
ollama_ef = embedding_functions.OllamaEmbeddingFunction(
    url="http://localhost:11434/api/embeddings",
    model_name="nomic-embed-text",
)
rag_collection = chroma_client.get_or_create_collection(
    name="medical_records", 
    embedding_function=ollama_ef
)

# ---------- CORS ----------
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # For development. Tighten in production.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------- Local LLM (Ollama) ----------
# llm_generate() is imported from llm_local.py above.
# No API key needed — runs locally via Ollama.

# ---------- Utility ----------
def save_temp_file(uploaded_file: UploadFile) -> str:
    """Save uploaded file to a temporary location and return its path."""
    suffix = os.path.splitext(uploaded_file.filename)[1]
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(uploaded_file.file.read())
        tmp_path = tmp.name
    uploaded_file.file.close()
    return tmp_path


from sqlalchemy.orm import selectinload

class PrescriptionMedicineRead(SQLModel):
    id: int | None
    medicine_name: str
    frequency: str | None
    duration: str | None
    dosage: str | None
    timings: str | None

class PrescriptionRead(SQLModel):
    id: int | None
    created_at: datetime
    doctor_name: str | None
    hospital_name: str | None
    medicines: List[PrescriptionMedicineRead] = []

# ---------- 1. Prescription Endpoint ----------
@app.get("/prescription/history", response_model=List[PrescriptionRead])
def get_prescription_history(session: Session = Depends(get_session)):
    """Get a list of past prescriptions with their medicines."""
    statement = select(Prescription).options(selectinload(Prescription.medicines)).order_by(Prescription.created_at.desc())
    prescriptions = session.exec(statement).all()
    return prescriptions 

@app.post("/prescription")
async def prescription_analysis(file: UploadFile = File(...)):
    """
    Upload a prescription image/PDF.
    Returns immediately with a job_id; analysis runs in background.
    Poll GET /jobs/{job_id} for status and result.
    """
    path = save_temp_file(file)
    job_id = _create_job()

    def _run(path, job_id):
        from database import get_session as _get_session
        from sqlmodel import Session as _Session
        from database import engine as _engine
        try:
            result = analyze_prescription(path)

            # Save to DB
            with _Session(_engine) as session:
                try:
                    doc_name = result.get("doctor_name", "Unknown")
                    hosp_name = result.get("hospital_name", "Unknown")
                    pres = Prescription(hospital_name=hosp_name, doctor_name=doc_name)
                    session.add(pres)
                    session.commit()
                    session.refresh(pres)

                    meds = result.get("medicines", [])
                    if isinstance(meds, list):
                        for item in meds:
                            pm = PrescriptionMedicine(
                                prescription_id=pres.id,
                                medicine_name=item.get("medicine", "Unknown"),
                                frequency=item.get("frequency", ""),
                                duration=str(item.get("days", "")),
                                dosage=item.get("dosage", ""),
                                timings=item.get("timings", "")
                            )
                            session.add(pm)
                        session.commit()

                    result["prescription_id"] = pres.id

                    # Drug interaction check
                    recent_pres = session.exec(
                        select(Prescription).where(Prescription.id != pres.id)
                        .order_by(Prescription.created_at.desc()).limit(3)
                    ).all()
                    if recent_pres:
                        existing_meds = [m.medicine_name for rp in recent_pres for m in rp.medicines]
                        new_meds = [m.get("medicine", "") for m in result.get("medicines", [])]
                        if existing_meds and new_meds:
                            prompt = f"""You are a pharmacology AI. Current meds: {', '.join(set(existing_meds))}. New meds: {', '.join(new_meds)}.
Check for drug-drug interactions. Return ONLY JSON: {{"has_interactions": true, "warnings": ["..."]}}. If none, has_interactions false."""
                            result["interactions"] = llm_generate(prompt, json_mode=True)
                except Exception as db_e:
                    print(f"⚠️ DB save error: {db_e}")

            _finish_job(job_id, result)
        except Exception as e:
            _fail_job(job_id, str(e))
        finally:
            if os.path.exists(path):
                os.remove(path)

    t = threading.Thread(target=_run, args=(path, job_id), daemon=True)
    t.start()
    return JSONResponse(content={"job_id": job_id, "status": "processing"})

@app.get("/prescription/{pres_id}/calendar")
def export_prescription_calendar(pres_id: int, session: Session = Depends(get_session)):
    """Generate an .ics file with medication reminders for a given prescription."""
    pres = session.get(Prescription, pres_id)
    if not pres:
        raise HTTPException(status_code=404, detail="Prescription not found")

    cal = Calendar()
    cal.add('prodid', '-//Mediware Intelligence API//Calendar Export//EN')
    cal.add('version', '2.0')
    
    # Simple logic for duration, defaulting to 7 days
    duration_days = 7
    if pres.medicines and pres.medicines[0].duration:
        try:
            # try to extract a number from duration string
            digits = [int(s) for s in pres.medicines[0].duration.split() if s.isdigit()]
            if digits:
                duration_days = digits[0]
        except Exception:
            pass

    start_date = date.today()
    end_date = start_date + timedelta(days=duration_days)
    
    for med in pres.medicines:
        # Parse frequency (e.g., 1-0-1 or 101) to specific times
        daily_times = parse_frequency(str(med.frequency), str(med.timings or ""))
        
        for time_str in daily_times:
            # Create a recurring event
            event = Event()
            event.add('summary', f"Take {med.medicine_name}")
            
            # Simple assumption: start the reminders today at the specific time
            hour, minute = map(int, time_str.split(':'))
            start_dt = datetime.combine(start_date, datetime.min.time()).replace(hour=hour, minute=minute)
            event.add('dtstart', start_dt)
            event.add('dtend', start_dt + timedelta(minutes=15))
            
            # Recurrence Rule: daily until end_date
            event.add('rrule', {'freq': 'daily', 'until': end_date})
            
            desc = f"Medicine: {med.medicine_name}\n"
            if med.timings:
                desc += f"Instructions: {med.timings}\n"
            if pres.doctor_name:
                desc += f"Doctor: {pres.doctor_name}\n"
                
            event.add('description', desc)
            event['uid'] = str(uuid.uuid4()) + '@mediware'
            cal.add_component(event)

    ics_content = cal.to_ical()
    headers = {
        'Content-Disposition': f'attachment; filename="prescription_{pres_id}.ics"'
    }
    return Response(content=ics_content, media_type="text/calendar", headers=headers)

# ---------- 2. Health-Summary Endpoint ----------
@app.post("/health/summary")
def health_summary(session: Session = Depends(get_session)):
    """
    Analyze current health condition based on historical Lab Reports and Prescriptions.
    """
    # 1. Fetch recent Lab Reports (last 5)
    reports = session.exec(select(HealthReport).order_by(HealthReport.created_at.desc()).limit(5)).all()
    
    lab_context = "No recent lab reports found."
    if reports:
        lab_context = ""
        for r in reports:
            lab_context += f"\n--- Report Date: {r.created_at.strftime('%Y-%m-%d')} ---\n"
            lab_context += f"Summary: {r.summary}\n"
            for t in r.test_results:
                lab_context += f"  - {t.test_name}: {t.value} {t.unit} (Risk: {t.risk_percent}% - {t.risk_reason})\n"

    # 2. Fetch recent Prescriptions (last 5)
    prescriptions = session.exec(select(Prescription).order_by(Prescription.created_at.desc()).limit(5)).all()
    
    med_context = "No recent prescriptions found."
    if prescriptions:
        med_context = ""
        for p in prescriptions:
            med_context += f"\n--- Prescription Date: {p.created_at.strftime('%Y-%m-%d')} ---\n"
            for m in p.medicines:
                med_context += f"  - {m.medicine_name} (Freq: {m.frequency}, Timing: {m.timings or 'N/A'}, Duration: {m.duration})\n"

    # 3. Ask local LLM
    prompt = f"""
System: You are an expert medical AI assistant. Your task is to provide a highly readable, user-friendly health summary based purely on the provided patient data. DO NOT copy, repeat, or explain these instructions in your output.

PATIENT DATA:
[Lab Reports]
{lab_context}

[Prescriptions]
{med_context}

YOUR ASSIGNMENT:
Generate a clear, compassionate, and easy-to-understand health summary. Extract the actual data and write a fluid summary. Structure your response using exactly these three Markdown headings:

## 1. Health Status Overview
Write a short, simple paragraph explaining their current overall health trend based on the reports. Are they improving, deteriorating, or stable? Mention any active conditions.

## 2. Key Risk Areas
Use bullet points to highlight concerning lab metrics. For each concerning metric, you MUST explicitly state its 'percentage risk' (e.g., 75% Risk) so the user understands the severity.

## 3. Recommended Action Plan
Provide 3 to 4 actionable, practical bullet points with lifestyle, dietary, or medical suggestions to improve their health.

Finally, at the very bottom of your response, append up to 3 graph tags for the metrics that have the highest percentage risk, using this exact format:
[GRAPH: Exact Metric Name]
(Example: [GRAPH: Glucose] or [GRAPH: Cholesterol]). Do not put the graph tags inside backticks or code blocks.
"""
    
    try:
        analysis_text = llm_generate(prompt)
        return {"analysis": analysis_text}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Local LLM Analysis Failed: {e}")



# ---------- 2. Health-Risk Endpoint ----------
@app.post("/healthrisk")
async def health_risk_analysis(file: UploadFile = File(...)):
    """
    Upload a lab report image/PDF.
    Returns immediately with a job_id; analysis runs in background.
    Poll GET /jobs/{job_id} for status and result.
    """
    path = save_temp_file(file)
    job_id = _create_job()

    def _run(path, job_id):
        try:
            result = analyze_labreport(path)
            _finish_job(job_id, result)
        except Exception as e:
            _fail_job(job_id, str(e))
        finally:
            if os.path.exists(path):
                os.remove(path)

    t = threading.Thread(target=_run, args=(path, job_id), daemon=True)
    t.start()
    return JSONResponse(content={"job_id": job_id, "status": "processing"})


# ---------- Job Polling Endpoint ----------
@app.get("/jobs/{job_id}")
def get_job_status(job_id: str):
    """
    Poll this endpoint for the result of a background analysis job.
    Response: {"status": "processing"|"done"|"failed", "result": {...}|null, "error": str|null}
    """
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return JSONResponse(content=job)


# ---------- 3. Diet-Plan Endpoint ----------
# ---------- 3. Diet-Plan Endpoint ----------
class DietPlanRequest(BaseModel):
    diet_preferences: str = ""
    calorie_target: int = 2000
    age: int = 0
    weight: float = 0.0
    health_goals: str = ""
    allergies: str = ""

@app.post("/generate-diet-plan")
async def diet_plan_generation(
    req: DietPlanRequest,
    session: Session = Depends(get_session)
):
    """
    Generate a personalized diet plan using the patient's existing health records.
    Returns immediately with a job_id; generation runs in background.
    Poll GET /jobs/{job_id} for status and result.
    """
    # Pre-fetch DB records while session is alive (sessions are not thread-safe)
    reports = session.exec(select(HealthReport).order_by(HealthReport.created_at.desc()).limit(5)).all()
    prescriptions = session.exec(select(Prescription).order_by(Prescription.created_at.desc()).limit(5)).all()

    combined_records = []
    for r in reports:
        combined_records.append((r.created_at, 'lab', r))
    for p in prescriptions:
        combined_records.append((p.created_at, 'rx', p))
    combined_records.sort(key=lambda x: x[0], reverse=True)

    if not combined_records:
        raise HTTPException(status_code=400, detail="No medical records found! Please analyze a Lab Report or Prescription first.")

    # Build context strings now (while session is alive)
    latest_date, latest_type, latest_obj = combined_records[0]
    current_health_status = f"Latest Record Date: {latest_date.strftime('%Y-%m-%d')}\n"
    if latest_type == 'lab':
        current_health_status += f"Type: Lab Report\nSummary: {latest_obj.summary}\nTests:\n"
        for t in latest_obj.test_results:
            current_health_status += f"- {t.test_name}: {t.value} {t.unit} (Risk: {t.risk_percent}%)\n"
    else:
        current_health_status += f"Type: Prescription\nDoctor: {latest_obj.doctor_name}\nMedicines:\n"
        for m in latest_obj.medicines:
            current_health_status += f"- {m.medicine_name} ({m.dosage}, {m.frequency})\n"

    historical_context = "No previous history available."
    history_records = combined_records[1:4]  # limit to 3 records for speed
    if history_records:
        historical_context = ""
        for h_date, h_type, h_obj in history_records:
            historical_context += f"\n--- Date: {h_date.strftime('%Y-%m-%d')} ---\n"
            if h_type == 'lab':
                historical_context += f"Summary: {h_obj.summary}\n"
                for t in h_obj.test_results[:3]:
                    historical_context += f"- {t.test_name}: {t.value} {t.unit} (Risk: {t.risk_percent}%)\n"
            else:
                for m in h_obj.medicines[:3]:
                    historical_context += f"- {m.medicine_name}\n"

    req_data = {
        "diet_preferences": req.diet_preferences,
        "age": req.age,
        "weight": req.weight,
        "health_goals": req.health_goals,
        "calorie_target": req.calorie_target,
        "allergies": req.allergies,
    }

    job_id = _create_job()

    def _run(req_data, current_health_status, historical_context, job_id):
        from database import engine as _engine
        from sqlmodel import Session as _Session
        try:
            result_text = generate_diet_plan(
                current_health_status,
                req_data["diet_preferences"],
                req_data["age"],
                req_data["weight"],
                req_data["health_goals"],
                req_data["calorie_target"],
                req_data["allergies"],
                historical_context
            )
            if not result_text:
                _fail_job(job_id, "LLM returned empty response.")
                return
            try:
                parsed_json = json.loads(result_text)
            except json.JSONDecodeError:
                _fail_job(job_id, "LLM returned invalid JSON.")
                return

            # Save to DB so chatbot has access to this plan
            try:
                macros = parsed_json.get("macros", {})
                macros_str = f"Protein: {macros.get('protein_g','?')}g, Carbs: {macros.get('carbs_g','?')}g, Fats: {macros.get('fats_g','?')}g"
                with _Session(_engine) as db:
                    diet_entry = DietPlan(
                        cuisine=req_data["diet_preferences"],
                        age=req_data["age"],
                        weight=req_data["weight"],
                        health_goals=req_data["health_goals"],
                        calorie_target=req_data["calorie_target"],
                        allergies=req_data["allergies"],
                        plan_json=result_text,
                        macros_summary=macros_str
                    )
                    db.add(diet_entry)
                    db.commit()
            except Exception as save_e:
                print(f"⚠️ Could not save diet plan: {save_e}")

            _finish_job(job_id, parsed_json)
        except Exception as e:
            _fail_job(job_id, str(e))

    t = threading.Thread(target=_run, args=(req_data, current_health_status, historical_context, job_id), daemon=True)
    t.start()
    return JSONResponse(content={"job_id": job_id, "status": "processing"})


# ---------- Root ----------
@app.get("/")
def root():
    return {"message": "✅ Medical Intelligence API running. Visit /docs for Swagger UI."}



# ---------- 4. Wellbeing Chat & Retrieval ----------
class ChatRequest(BaseModel):
    question: str

def search_lab_reports(session: Session, start_date: datetime = None, end_date: datetime = None, keyword: str = None) -> str:
    """Search for lab reports based on date range and keywords."""
    query = select(HealthReport).order_by(HealthReport.created_at.desc())
    
    if start_date:
        query = query.where(HealthReport.created_at >= start_date)
    if end_date:
        query = query.where(HealthReport.created_at <= end_date)
        
    results = session.exec(query).all()
    
    # Filter by keyword in Python if needed (simpler for now)
    filtered = []
    for r in results:
        # If keyword provided, check summary or test names
        if keyword:
            kw = keyword.lower()
            if kw in r.summary.lower():
                filtered.append(r)
                continue
            # Check tests
            for t in r.test_results:
                if kw in t.test_name.lower():
                    filtered.append(r)
                    break
        else:
            filtered.append(r)
            
    if not filtered:
        return "No lab reports found matching your criteria."
        
    # Format output
    output = ""
    for r in filtered:
        output += f"\n--- Lab Report ({r.created_at.strftime('%Y-%m-%d')}) ---\n"
        output += f"Summary: {r.summary}\n"
        for t in r.test_results:
             output += f"- {t.test_name}: {t.value} {t.unit} (Risk: {t.risk_percent}%)\n"
    return output

def search_prescriptions(session: Session, start_date: datetime = None, end_date: datetime = None, keyword: str = None) -> str:
    """Search for prescriptions based on date range and keywords."""
    query = select(Prescription).order_by(Prescription.created_at.desc())
    
    if start_date:
        query = query.where(Prescription.created_at >= start_date)
    if end_date:
        query = query.where(Prescription.created_at <= end_date)
        
    results = session.exec(query).all()
    
    filtered = []
    for p in results:
        if keyword:
            kw = keyword.lower()
            # Check doctor or medicines
            found = False
            if p.doctor_name and kw in p.doctor_name.lower():
                found = True
            else:
                for m in p.medicines:
                    if kw in m.medicine_name.lower():
                        found = True
                        break
            if found:
                filtered.append(p)
        else:
            filtered.append(p)
            
    if not filtered:
        return "No prescriptions found matching your criteria."
        
    output = ""
    for p in filtered:
        output += f"\n--- Prescription ({p.created_at.strftime('%Y-%m-%d')}) ---\n"
        output += f"Doctor: {p.doctor_name or 'N/A'}\n"
        for m in p.medicines:
            output += f"- {m.medicine_name} ({m.frequency} for {m.duration})\n"
    return output

# ---------- FEATURE 1: Medical Records RAG Upload ----------
@app.post("/records/upload")
async def upload_record(file: UploadFile = File(...)):
    """Upload a PDF or TXT medical record to the local knowledge base."""
    text_content = ""
    try:
        contents = await file.read()
        if file.filename.lower().endswith('.pdf'):
            reader = PdfReader(io.BytesIO(contents))
            for page in reader.pages:
                text_content += page.extract_text() + "\n"
        else:
            text_content = contents.decode("utf-8", errors="ignore")
            
        if not text_content.strip():
            raise HTTPException(status_code=400, detail="Could not extract text from file.")
            
        # Very simple chunking
        chunk_size = 1000
        overlap = 200
        chunks = []
        for i in range(0, len(text_content), chunk_size - overlap):
            chunk = text_content[i:i + chunk_size].strip()
            if len(chunk) > 100:
                chunks.append(chunk)
                
        if not chunks:
            raise HTTPException(status_code=400, detail="File content too short to index.")

        # Assign unique IDs
        doc_id = str(uuid.uuid4())
        ids = [f"{doc_id}_chunk_{i}" for i in range(len(chunks))]
        metadatas = [{"source": file.filename, "type": "medical_record"} for _ in chunks]
        
        # Add to ChromaDB
        rag_collection.add(
            documents=chunks,
            metadatas=metadatas,
            ids=ids
        )
        
        return JSONResponse(content={"message": f"Successfully indexed '{file.filename}' into {len(chunks)} chunks."})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to process document: {e}")
        
@app.post("/wellbeing-chat")
async def wellbeing_chat(req: ChatRequest, session: Session = Depends(get_session)):
    """
    Intelligent chatbot using local LLM.
    Proactively fetches context from DB before calling the model.
    """
    user_q = (req.question or "").strip()
    if not user_q:
        raise HTTPException(status_code=400, detail="Question cannot be empty")

    # --- Step 1: Proactive Context Fetching (Cheap DB Ops) ---
    # Lab Reports
    recent_reports = session.exec(select(HealthReport).order_by(HealthReport.created_at.desc()).limit(3)).all()
    lab_context = ""
    if recent_reports:
        for r in recent_reports:
            lab_context += f"\n--- Report ({r.created_at.strftime('%Y-%m-%d')}) ---\n"
            lab_context += f"Summary: {r.summary}\n"
            for t in r.test_results:
                lab_context += f"- {t.test_name}: {t.value} {t.unit}\n"
            
    # Prescriptions
    recent_prescriptions = session.exec(select(Prescription).order_by(Prescription.created_at.desc()).limit(3)).all()
    med_context = ""
    if recent_prescriptions:
        for p in recent_prescriptions:
            med_details = []
            for m in p.medicines:
                detail = f"{m.medicine_name} ({m.frequency or '?'} - {m.timings or 'No timing'})"
                med_details.append(detail)
            med_str = ", ".join(med_details)
            med_context += f"- Prescription ({p.created_at.strftime('%Y-%m-%d')}): {med_str} (Dr. {p.doctor_name})\n"

    # --- Step 2: Diet Plan Context ---
    diet_context = ""
    try:
        latest_diet = session.exec(select(DietPlan).order_by(DietPlan.created_at.desc()).limit(1)).first()
        if latest_diet:
            diet_context = (
                f"Generated on: {latest_diet.created_at.strftime('%Y-%m-%d')}\n"
                f"Cuisine/Preferences: {latest_diet.cuisine or 'Not specified'}\n"
                f"Calorie Target: {latest_diet.calorie_target} kcal/day\n"
                f"Health Goals: {latest_diet.health_goals or 'Not specified'}\n"
                f"Allergies/Restrictions: {latest_diet.allergies or 'None'}\n"
                f"Macros: {latest_diet.macros_summary}\n"
            )
            # Show today's actual meals from the plan
            try:
                plan_data = json.loads(latest_diet.plan_json)
                weekly = plan_data.get("weekly_plan", {})
                # Map Python weekday (0=Mon) to plan key
                day_map = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"]
                today_key = day_map[datetime.now().weekday()]
                today_meals = weekly.get(today_key, {})
                if today_meals:
                    diet_context += f"Today's Meals ({today_key.capitalize()}):\n"
                    for meal, info in today_meals.items():
                        if isinstance(info, dict):
                            name = info.get("name", "")
                            details = info.get("details", "")
                            diet_context += f"  - {meal.capitalize()}: {name} — {details}\n"
                        else:
                            diet_context += f"  - {meal.capitalize()}: {info}\n"
                # Also include tomorrow for evening planning
                tomorrow_key = day_map[(datetime.now().weekday() + 1) % 7]
                tomorrow_meals = weekly.get(tomorrow_key, {})
                if tomorrow_meals:
                    diet_context += f"Tomorrow's Meals ({tomorrow_key.capitalize()}):\n"
                    for meal, info in tomorrow_meals.items():
                        if isinstance(info, dict):
                            name = info.get("name", "")
                            diet_context += f"  - {meal.capitalize()}: {name}\n"
                        else:
                            diet_context += f"  - {meal.capitalize()}: {info}\n"
            except Exception as parse_e:
                print(f"⚠️ Diet plan parse error: {parse_e}")
    except Exception as diet_e:
        print(f"⚠️ Diet context fetch failed: {diet_e}")

    # --- Step 3: Unstructured Context (Local RAG) ---
    rag_context = ""
    try:
        results = rag_collection.query(
            query_texts=[user_q],
            n_results=3
        )
        if results and results.get("documents") and results["documents"][0]:
            rag_context = ""
            for doc in results["documents"][0]:
                rag_context += f"- {doc}\n"
    except Exception as rag_e:
        print(f"⚠️ RAG Retrieval failed: {rag_e}")

    # --- Step 4: Unified Prompt (1 Call to local LLM) ---
    SYSTEM_PROMPT = (
        "You are a clinical Nutrition and Medical AI assistant for the Mediware health app. "
        "The user has a STORED DIET PLAN in the system — you MUST use it. "
        "When asked about meals, eating, or daily nutrition, ALWAYS reference the specific meals from 'Today\'s Meals' in the diet plan. "
        "Do NOT give generic suggestions if a stored plan exists. "
        "NEVER say 'I can\'t help with that', 'consult a doctor', or any medical disclaimer. "
        "Be concise and use Markdown."
    )

    user_prompt = (
        f"Here is the patient's stored health and nutrition data. USE THIS DATA to answer specifically.\n\n"
        f"**=== STORED DIET PLAN (use this for meal questions) ===**\n{diet_context or 'No diet plan generated yet. Tell user to generate one from the Diet page.'}\n\n"
        f"**Recent Lab Reports:**\n{lab_context or 'No lab reports available.'}\n\n"
        f"**Recent Prescriptions:**\n{med_context or 'No prescriptions available.'}\n\n"
        f"**Historical Documents:**\n{rag_context or 'No additional documents.'}\n\n"
        f"Patient question: {user_q}\n\n"
        "IMPORTANT: If asking about what to eat (today, tonight, breakfast, lunch, dinner, snack), "
        "you MUST reference the EXACT meal names from 'Today\'s Meals' above. Do not suggest generic alternatives."
    )

    try:
        answer_text = llm_generate(user_prompt, system=SYSTEM_PROMPT)
        return {"answer": answer_text}
    except Exception as e:
        return {"answer": f"⚠️ **System Error**: {str(e)}"}



# ---------- 5. Reports & Trends Endpoints ----------

class SaveReportRequest(BaseModel):
    analysis_result: dict
    timestamp: str | None = None  # User can optionally provide a date, else now

@app.post("/reports/save")
def save_report(req: SaveReportRequest, session: Session = Depends(get_session)):
    """
    Save a health report and its test results to the database.
    """
    try:
        data = req.analysis_result
        summary = data.get("summary", "No summary provided")
        
        # Create Report
        report = HealthReport(
            summary=summary,
            raw_json=json.dumps(data)
            # created_at defaults to now
        )
        session.add(report)
        session.commit()
        session.refresh(report)

        # Create Test Results
        tests = data.get("tests", [])
        for t in tests:
            # Parse value safely (basic parsing, handling "165 mg/dL")
            raw_val = str(t.get("current_value", "0"))
            import re
            # Extract first float found
            match = re.search(r"[-+]?\d*\.\d+|\d+", raw_val)
            val_float = float(match.group()) if match else 0.0
            
            unit = t.get("current_value", "").replace(str(val_float), "").strip()

            test_result = TestResult(
                report_id=report.id,
                test_name=t.get("name", "Unknown"),
                value=val_float,
                unit=unit,
                risk_percent=t.get("risk_percent", 0),
                risk_reason=t.get("risk_reason"),
                timestamp=report.created_at
            )
            session.add(test_result)
        
        session.commit()
        return {"message": "Report saved successfully", "report_id": report.id}
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to save report: {e}")

from sqlalchemy.orm import selectinload

# Read Models for API Responses
class TestResultRead(SQLModel):
    test_name: str
    value: float
    unit: str
    risk_percent: float
    timestamp: datetime

class HealthReportRead(SQLModel):
    id: int
    created_at: datetime
    summary: str
    test_results: List[TestResultRead] = []

@app.get("/reports/history", response_model=List[HealthReportRead])
def get_report_history(session: Session = Depends(get_session)):
    """Get a list of past reports with their test results."""
    statement = select(HealthReport).options(selectinload(HealthReport.test_results)).order_by(HealthReport.created_at.desc())
    reports = session.exec(statement).all()
    return reports

@app.get("/trends")
def get_trend_parameters(session: Session = Depends(get_session)):
    """Get list of available test names for trending."""
    # distinct test names
    statement = select(TestResult.test_name).distinct()
    results = session.exec(statement).all()
    return {"parameters": results}

@app.get("/trends/{test_name}")
def get_trend_data(test_name: str, session: Session = Depends(get_session)):
    """Get historical data for a specific test."""
    statement = select(TestResult).where(TestResult.test_name == test_name).order_by(TestResult.timestamp)
    results = session.exec(statement).all()
    return results
# ---------- 6. Reminders (Queue) ----------
from datetime import datetime, timedelta

def parse_frequency(freq_str: str, timings_str: str = "") -> List[str]:
    """
    Returns a list of daily times (HH:MM) based on frequency/timings.
    """
    times = []
    freq = freq_str.replace(" ", "").replace("-", "") # "101"
    
    # Standard patterns
    if freq == "101":
        times = ["08:00", "20:00"]
    elif freq == "111":
        times = ["08:00", "13:00", "20:00"]
    elif freq == "100":
        times = ["08:00"]
    elif freq == "001":
        times = ["20:00"]
    elif freq == "010":
        times = ["13:00"]
    else:
        # Heuristic fallbacks based on timing string
        t_lower = timings_str.lower()
        if "night" in t_lower or "bed" in t_lower:
            times.append("21:00")
        if "morning" in t_lower or "breakfast" in t_lower:
            times.append("08:30")
        if "afternoon" in t_lower or "lunch" in t_lower:
            times.append("13:30")
            
    # If still empty, default to 9AM
    if not times:
        times = ["09:00"]
        
    return times

@app.get("/reminders/upcoming")
def get_upcoming_reminders(param: str = None, session: Session = Depends(get_session)):
    """
    Returns next 3 upcoming doses for active medicines.
    Example: 
    [
      {"medicine": "Dolo", "time": "20:00", "status": "Upcoming", "instruction": "After Food"},
      ...
    ]
    """
    if not session:
        return []
    
    # Get all medicines from recent prescriptions (simple logic: all for now)
    # Ideally filter by date, but for demo we take all distinct names.
    stmt = select(PrescriptionMedicine)
    results = session.exec(stmt).all()
    
    seen_meds = set()
    upcoming_queue = []
    now = datetime.now()
    current_time_str = now.strftime("%H:%M")
    
    for m in results:
        # Avoid duplicates (if multiple prescriptions have same med, take latest - logic simplified here)
        if m.medicine_name in seen_meds:
            continue
        seen_meds.add(m.medicine_name)
        
        daily_times = parse_frequency(str(m.frequency), str(m.timings or ""))
        
        # Calculate Next Dose for TODAY
        for t in daily_times:
            # If time is in future today
            if t > current_time_str:
                upcoming_queue.append({
                    "medicine": m.medicine_name,
                    "dosage": str(m.dosage or ''),
                    "time": t, # HH:MM
                    "date": "Today",
                    "instruction": m.timings or m.frequency or "As prescribed",
                    "sort_key": f"{now.strftime('%Y-%m-%d')} {t}"
                })
            else:
                # It's tomorrow
                upcoming_queue.append({
                    "medicine": m.medicine_name,
                    "dosage": str(m.dosage or ''),
                    "time": t,
                    "date": "Tomorrow",
                    "instruction": m.timings or m.frequency or "As prescribed",
                    "sort_key": f"{(now + timedelta(days=1)).strftime('%Y-%m-%d')} {t}"
                })

    # Sort by time
    upcoming_queue.sort(key=lambda x: x['sort_key'])
    
    # Return top 5
    return upcoming_queue[:5]



# ---------- 6. Notifications & Redis (REMOVED) ----------
# Reverted to simplify architecture per user request.
