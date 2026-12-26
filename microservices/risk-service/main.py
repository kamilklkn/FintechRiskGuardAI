"""Risk Scoring Service - Analyzes merchant applications and provides risk scores"""
from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import Column, String, DateTime, JSON, Float, Text
from datetime import datetime
import asyncio
import sys
import os
import uuid
import json
import re
from typing import List
from PIL import Image
import pytesseract
import io

# Add shared to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from shared.models import (
    RiskScoreRequest, RiskScoreResponse, RiskScoreSource,
    HealthResponse, ReportRequest, EmailRecipient
)
from shared.database import Base, get_db, engine, init_db

# Add core framework to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))
from local_agent_framework import Agent, Task
from scoring import (
    build_recommendations, build_summary, calculate_risk_score, evaluate_sources
)

# Database Models
class RiskApplicationDB(Base):
    __tablename__ = "risk_applications"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    merchant_name = Column(String, nullable=False)
    company_info = Column(JSON, nullable=False)
    authorized_person = Column(JSON, nullable=False)
    documents = Column(JSON, nullable=False)
    risk_score = Column(Float, default=0.0)
    risk_category = Column(String, default="PENDING")
    sources = Column(JSON, default=[])
    summary = Column(Text, default="")
    recommendations = Column(JSON, default=[])
    status = Column(String, default="pending")  # pending, processing, completed, failed
    created_at = Column(DateTime, default=datetime.utcnow)
    processed_at = Column(DateTime, nullable=True)

# Create tables
init_db()

# FastAPI App
app = FastAPI(title="Risk Scoring Service", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def create_risk_agent():
    """Create specialized risk scoring agent"""
    agent = Agent(
        model="ollama/llama3.2",
        name="Risk Scoring Agent",
        role="Financial Risk Analyst",
        goal="Explain merchant risk assessments clearly and accurately",
        instructions="""You are a financial risk analyst specializing in merchant onboarding.

You receive findings and a score that were already calculated.
Summarize them in a few short paragraphs, name the main risks, and say which
sources still need a manual check. Never invent findings."""
    )
    return agent

async def summarize_findings(company_info: dict, sources: list, risk_score: float,
                             risk_category: str) -> str:
    """Ask the language model to explain the findings. It never changes the score."""
    findings = build_summary(sources, risk_score, risk_category)
    task = Task(description=f"""
Explain this merchant risk assessment to a risk analyst.

Company: {company_info['merchant_name']} ({company_info['company_type']})
Location: {company_info['city']}, {company_info['district']}

Findings:
{findings}

Use only the findings above. Do not claim that a source was verified if the
findings say it was not queried. Do not change the score or the category.
""")
    try:
        # agent.do() blocks, so keep it off the event loop
        result = await asyncio.to_thread(create_risk_agent().do, task)
        return str(result) if result else findings
    except Exception as e:
        print(f"AI summary unavailable, using rule-based summary: {e}")
        return findings

async def process_risk_scoring(application_id: str, application: dict, db: Session):
    """Background task to process risk scoring"""
    try:
        # Get application from database
        db_app = db.query(RiskApplicationDB).filter(RiskApplicationDB.id == application_id).first()
        if not db_app:
            return

        # Update status
        db_app.status = "processing"
        db.commit()

        # Extract data
        company_info = application["company_info"]

        # Score from the application data, then let the model explain the result
        sources = evaluate_sources(company_info)
        risk_score, risk_category = calculate_risk_score(sources)
        recommendations = build_recommendations(sources, risk_category)
        summary = await summarize_findings(company_info, sources, risk_score, risk_category)

        # Update database
        db_app.risk_score = risk_score
        db_app.risk_category = risk_category
        db_app.sources = sources
        db_app.summary = summary
        db_app.recommendations = recommendations
        db_app.status = "completed"
        db_app.processed_at = datetime.utcnow()

        db.commit()

    except Exception as e:
        # Mark as failed
        db_app = db.query(RiskApplicationDB).filter(RiskApplicationDB.id == application_id).first()
        if db_app:
            db_app.status = "failed"
            db_app.summary = f"Error: {str(e)}"
            db.commit()

@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Health check endpoint"""
    return HealthResponse(
        service="risk-service",
        status="healthy",
        version="1.0.0",
        timestamp=datetime.utcnow().isoformat()
    )

@app.post("/risk-score")
async def create_risk_score(
    request: RiskScoreRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Create a risk score for merchant application"""
    try:
        # Create application record
        application_data = request.application.model_dump()

        db_app = RiskApplicationDB(
            merchant_name=application_data["company_info"]["merchant_name"],
            company_info=application_data["company_info"],
            authorized_person=application_data["authorized_person"],
            documents=application_data["documents"],
            status="pending"
        )

        db.add(db_app)
        db.commit()
        db.refresh(db_app)

        # Start background processing
        background_tasks.add_task(
            process_risk_scoring,
            db_app.id,
            application_data,
            db
        )

        return {
            "application_id": db_app.id,
            "status": "processing",
            "message": "Risk scoring started. Check status at /risk-score/{application_id}"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/risk-score/{application_id}")
async def get_risk_score(application_id: str, db: Session = Depends(get_db)):
    """Get risk score by application ID"""
    app = db.query(RiskApplicationDB).filter(RiskApplicationDB.id == application_id).first()

    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    return {
        "application_id": app.id,
        "merchant_name": app.merchant_name,
        "status": app.status,
        "risk_score": app.risk_score,
        "risk_category": app.risk_category,
        "sources": app.sources,
        "summary": app.summary,
        "recommendations": app.recommendations,
        "created_at": app.created_at.isoformat(),
        "processed_at": app.processed_at.isoformat() if app.processed_at else None
    }

@app.get("/risk-scores")
async def list_risk_scores(db: Session = Depends(get_db)):
    """List all risk scores"""
    apps = db.query(RiskApplicationDB).order_by(RiskApplicationDB.created_at.desc()).all()

    return [
        {
            "application_id": app.id,
            "merchant_name": app.merchant_name,
            "risk_score": app.risk_score,
            "risk_category": app.risk_category,
            "status": app.status,
            "created_at": app.created_at.isoformat()
        }
        for app in apps
    ]

# ============ OCR DOCUMENT PROCESSING ============

@app.post("/ocr-extract")
async def ocr_extract_data(files: List[UploadFile] = File(...)):
    """
    Extract merchant information from uploaded documents using Tesseract OCR + AI
    Processes: Tax plates, trade registry, MERSIS documents, contracts
    """
    try:
        extracted_data = {}
        all_texts = []

        # Process each uploaded file with real OCR
        for file in files:
            content = await file.read()

            # Perform OCR on image
            try:
                image = Image.open(io.BytesIO(content))
                # Use Tesseract to extract text (Turkish + English)
                ocr_text = pytesseract.image_to_string(image, lang='tur+eng')
                all_texts.append(ocr_text)
                print(f"OCR extracted from {file.filename}:\n{ocr_text[:500]}...")  # Debug

            except Exception as ocr_error:
                print(f"OCR error for {file.filename}: {str(ocr_error)}")
                continue

        # Combine all extracted texts
        combined_text = "\n\n".join(all_texts)

        # Use AI agent to intelligently parse the OCR text
        if combined_text.strip():
            agent = create_ocr_agent()

            prompt = f"""
            Aşağıdaki OCR ile çıkarılan metinden merchant bilgilerini çıkar.
            Türkçe karakterlere dikkat et (ş, ğ, ü, ö, ç, ı).

            OCR METNİ:
            {combined_text}

            Şu bilgileri çıkar (varsa):
            - Şirket adı / Ünvanı
            - MERSIS numarası (16 rakam)
            - VKN / Vergi numarası (10 rakam)
            - Tam adres (şehir ve ilçe dahil)
            - Şirket tipi (LIMITED, ANONIM, veya SAHIS)
            - Yetkili kişi: ad, soyad, TC kimlik no, email, telefon

            SADECE JSON formatında döndür. Bulunamayanlar için null kullan.
            {{
                "merchant_name": "...",
                "trade_name": "...",
                "mersis_number": "...",
                "tax_number": "...",
                "address": "...",
                "city": "...",
                "district": "...",
                "company_type": "LIMITED/ANONIM/SAHIS",
                "first_name": "...",
                "last_name": "...",
                "tc_number": "...",
                "email": "...",
                "phone": "..."
            }}
            """

            task = Task(description=prompt)
            result = agent.do(task)

            # Parse AI response as JSON
            try:
                # Extract JSON from response
                json_match = re.search(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', result, re.DOTALL)
                if json_match:
                    extracted_data = json.loads(json_match.group())
                else:
                    # Fallback: extract with regex from OCR text
                    extracted_data = extract_with_regex(combined_text)
            except:
                extracted_data = extract_with_regex(combined_text)
        else:
            # No OCR text, try filename extraction
            for file in files:
                sample_data = extract_from_filename(file.filename)
                for key, value in sample_data.items():
                    if value and not extracted_data.get(key):
                        extracted_data[key] = value

        # Clean and validate extracted data
        extracted_data = clean_extracted_data(extracted_data)

        return {
            "success": True,
            "extracted_data": extracted_data,
            "files_processed": len(files),
            "ocr_text_length": len(combined_text),
            "message": f"{len(files)} belge başarıyla işlendi ve {len(extracted_data)} alan çıkarıldı"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"OCR processing failed: {str(e)}")


def extract_with_regex(text: str) -> dict:
    """Extract merchant information from OCR text using regex patterns"""
    data = {}

    # Extract MERSIS number (16 digits)
    mersis_match = re.search(r'MERSIS[:\s]*([0-9]{16})|([0-9]{16})', text, re.IGNORECASE)
    if mersis_match:
        data["mersis_number"] = mersis_match.group(1) or mersis_match.group(2)

    # Extract VKN/Tax Number (10 digits)
    vkn_patterns = [
        r'VKN[:\s]*([0-9]{10})',
        r'VERGİ\s+NO[:\s]*([0-9]{10})',
        r'VERGİ\s+KİMLİK\s+NO[:\s]*([0-9]{10})',
        r'(?:^|\s)([0-9]{10})(?:\s|$)'
    ]
    for pattern in vkn_patterns:
        vkn_match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if vkn_match:
            data["tax_number"] = vkn_match.group(1)
            break

    # Extract TC Number (11 digits)
    tc_match = re.search(r'T\.?C\.?\s*(?:KİMLİK\s+NO)?[:\s]*([0-9]{11})', text, re.IGNORECASE)
    if tc_match:
        data["tc_number"] = tc_match.group(1)

    # Extract email
    email_match = re.search(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', text)
    if email_match:
        data["email"] = email_match.group(0)

    # Extract phone number (Turkish formats)
    phone_patterns = [
        r'(?:0|\+90)?[\s]?([0-9]{3})[\s]?([0-9]{3})[\s]?([0-9]{2})[\s]?([0-9]{2})',
        r'(?:0|\+90)?[\s]?([0-9]{3})[\s]?([0-9]{7})'
    ]
    for pattern in phone_patterns:
        phone_match = re.search(pattern, text)
        if phone_match:
            data["phone"] = ''.join(phone_match.groups())
            break

    # Extract company name patterns
    company_patterns = [
        r'((?:[A-ZÇĞİÖŞÜ][a-zçğıöşü]+\s+){1,5}(?:LİMİTED|ANONİM|TİCARET|A\.Ş\.|LTD\.|ŞTİ\.))',
        r'ÜNVAN[:\s]+(.*?)(?:\n|$)',
        r'ŞİRKET\s+ADI[:\s]+(.*?)(?:\n|$)'
    ]
    for pattern in company_patterns:
        name_match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if name_match:
            data["merchant_name"] = name_match.group(1).strip()
            break

    # Extract address (look for common address patterns)
    address_patterns = [
        r'ADRES[:\s]+(.*?)(?:\n\n|$)',
        r'(?:MAH(?:ALLE)?\.?|CAD(?:DE)?\.?|SOK(?:AK)?\.?).*?(?:\d+/\d+|\d+)',
    ]
    for pattern in address_patterns:
        address_match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if address_match:
            data["address"] = address_match.group(1).strip() if address_match.lastindex else address_match.group(0).strip()
            break

    # Extract city (Turkish cities)
    cities = ['İSTANBUL', 'ANKARA', 'İZMİR', 'BURSA', 'ANTALYA', 'ADANA', 'KOCAELİ', 'KONYA', 'GAZİANTEP', 'MERSİN']
    for city in cities:
        if city in text.upper():
            data["city"] = city.title()
            break

    # Extract company type
    if re.search(r'LİMİTED|LTD|L\.T\.D', text, re.IGNORECASE):
        data["company_type"] = "LIMITED"
    elif re.search(r'ANONİM|A\.Ş|A\.S\.', text, re.IGNORECASE):
        data["company_type"] = "ANONIM"
    elif re.search(r'ŞAHIS|ŞAHİS', text, re.IGNORECASE):
        data["company_type"] = "SAHIS"

    # Extract first and last name (look for authorized person)
    name_patterns = [
        r'YETKİLİ[:\s]+([A-ZÇĞİÖŞÜ][a-zçğıöşü]+)\s+([A-ZÇĞİÖŞÜ][a-zçğıöşü]+)',
        r'(?:^|\n)([A-ZÇĞİÖŞÜ][a-zçğıöşü]+)\s+([A-ZÇĞİÖŞÜ][a-zçğıöşü]+)'
    ]
    for pattern in name_patterns:
        name_match = re.search(pattern, text, re.MULTILINE)
        if name_match:
            data["first_name"] = name_match.group(1)
            data["last_name"] = name_match.group(2)
            break

    return data


def clean_extracted_data(data: dict) -> dict:
    """Clean and validate extracted data"""
    cleaned = {}

    # Clean merchant_name
    if data.get("merchant_name"):
        name = data["merchant_name"].strip()
        # Remove extra whitespace
        name = re.sub(r'\s+', ' ', name)
        cleaned["merchant_name"] = name

    # Validate and clean MERSIS (must be 16 digits)
    if data.get("mersis_number"):
        mersis = re.sub(r'\D', '', str(data["mersis_number"]))
        if len(mersis) == 16:
            cleaned["mersis_number"] = mersis

    # Validate and clean VKN (must be 10 digits)
    if data.get("tax_number"):
        vkn = re.sub(r'\D', '', str(data["tax_number"]))
        if len(vkn) == 10:
            cleaned["tax_number"] = vkn

    # Clean address
    if data.get("address"):
        address = data["address"].strip()
        address = re.sub(r'\s+', ' ', address)
        cleaned["address"] = address

    # Clean city
    if data.get("city"):
        cleaned["city"] = data["city"].strip().title()

    # Clean district
    if data.get("district"):
        cleaned["district"] = data["district"].strip().title()

    # Validate company_type
    if data.get("company_type"):
        company_type = data["company_type"].upper()
        if company_type in ["LIMITED", "ANONIM", "SAHIS"]:
            cleaned["company_type"] = company_type

    # Clean first_name
    if data.get("first_name"):
        cleaned["first_name"] = data["first_name"].strip().title()

    # Clean last_name
    if data.get("last_name"):
        cleaned["last_name"] = data["last_name"].strip().title()

    # Validate and clean TC number (must be 11 digits)
    if data.get("tc_number"):
        tc = re.sub(r'\D', '', str(data["tc_number"]))
        if len(tc) == 11:
            cleaned["tc_number"] = tc

    # Validate and clean email
    if data.get("email"):
        email = data["email"].strip().lower()
        if re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', email):
            cleaned["email"] = email

    # Clean and format phone number
    if data.get("phone"):
        phone = re.sub(r'\D', '', str(data["phone"]))
        # Ensure it starts with proper format
        if phone.startswith('90'):
            phone = phone[2:]
        if phone.startswith('0'):
            phone = phone[1:]
        if len(phone) == 10:
            cleaned["phone"] = f"0{phone}"

    return cleaned


def extract_from_filename(filename: str) -> dict:
    """Extract information from filename patterns"""
    data = {}

    # Extract company name patterns
    if "ticaret" in filename.lower() or "ltd" in filename.lower() or "anonim" in filename.lower():
        name_match = re.search(r'([A-ZÇĞİÖŞÜ][a-zçğıöşü]+(?:\s+[A-ZÇĞİÖŞÜ][a-zçğıöşü]+)*)', filename)
        if name_match:
            data["merchant_name"] = name_match.group(1)

    # Extract MERSIS (16 digits)
    mersis_match = re.search(r'\b(\d{16})\b', filename)
    if mersis_match:
        data["mersis_number"] = mersis_match.group(1)

    # Extract VKN (10 digits)
    vkn_match = re.search(r'\b(\d{10})\b', filename)
    if vkn_match and not mersis_match:
        data["tax_number"] = vkn_match.group(1)

    # Extract company type
    if "limited" in filename.lower() or "ltd" in filename.lower():
        data["company_type"] = "LIMITED"
    elif "anonim" in filename.lower() or "a.s" in filename.lower() or "a.ş" in filename.lower():
        data["company_type"] = "ANONIM"
    elif "sahis" in filename.lower() or "şahıs" in filename.lower():
        data["company_type"] = "SAHIS"

    return data


def create_ocr_agent():
    """Create an agent specifically for OCR text extraction"""
    return Agent(
        model="ollama/llama3.2",
        name="OCR Extraction Agent",
        role="Document Processing Specialist",
        goal="Extract structured merchant information from business documents",
        instructions="""You are an OCR specialist that extracts merchant information from documents.
        Focus on extracting:
        - Company names and trade names
        - Registration numbers (MERSIS, VKN)
        - Addresses (with city and district)
        - Contact information
        - Authorized person details

        Return data in clean JSON format."""
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8004)
