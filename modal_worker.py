"""Modal worker for long-running OpenDraft generation jobs."""

import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import modal
from fastapi import HTTPException, Request

sys.path.insert(0, "/root/engine")

app = modal.App("opendraft-generation")
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libpango-1.0-0", "libpangoft2-1.0-0", "libharfbuzz0b", "libffi-dev", "shared-mime-info")
    .pip_install(
        "fastapi>=0.115.0", "anthropic>=0.20.0,<1.0.0", "openai>=1.0.0,<2.0.0",
        "google-genai>=1.0.0,<2.0.0", "pybtex>=0.24.0,<0.25.0", "citeproc-py>=0.6.0,<0.7.0",
        "PyYAML>=6.0.0,<7.0.0", "markdown>=3.5.0,<4.0.0", "weasyprint>=60.0,<70.0",
        "python-docx>=1.0.0,<2.0.0", "requests>=2.31.0,<3.0.0",
        "beautifulsoup4>=4.12.0,<5.0.0", "lxml>=4.9.0,<6.0.0",
        "python-dotenv>=1.0.0,<2.0.0", "rich>=13.0.0,<14.0.0",
        "psutil>=5.9.0,<7.0.0", "tenacity>=8.2.0,<10.0.0",
        "pydantic>=2.0.0", "supabase>=2.0.0",
    )
    .add_local_dir("engine", remote_path="/root/engine")
)

def _supabase():
    from supabase import create_client
    return create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])

def _update_job(client, job_id: str, values: dict):
    client.table("opendraft_jobs").update(values).eq("id", job_id).execute()

@app.function(image=image, secrets=[modal.Secret.from_name("opendraft-runtime")], timeout=3600, cpu=4, memory=8192)
def run_generation(job_id: str, request_data: dict):
    """Run the OpenDraft pipeline and upload its final artifacts."""
    from draft_generator import generate_draft

    client = _supabase()
    output_dir = Path(tempfile.gettempdir()) / "opendraft_jobs" / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    _update_job(client, job_id, {
        "status": "processing", "current_phase": "generation", "progress_percent": 5,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })

    try:
        pdf_path, docx_path = generate_draft(
            topic=request_data["topic"],
            language=request_data.get("language", "en"),
            academic_level=request_data.get("academic_level", "master"),
            output_dir=output_dir, skip_validation=True, verbose=False,
            output_type=request_data.get("output_type", "full"),
            author_name=request_data.get("author_name"),
            institution=request_data.get("institution"),
            citation_style=request_data.get("citation_style", "apa"),
        )
        bucket = os.getenv("OPENDRAFT_STORAGE_BUCKET", "opendraft-outputs")
        artifacts = {}
        for label, path in (("pdf", Path(pdf_path)), ("docx", Path(docx_path))):
            if not path.is_file():
                raise FileNotFoundError(f"Expected {label.upper()} output was not created")
            storage_path = f"{job_id}/{label}{path.suffix}"
            content_type = "application/pdf" if label == "pdf" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            client.storage.from_(bucket).upload(
                storage_path, path.read_bytes(),
                file_options={"content-type": content_type, "upsert": "true"},
            )
            signed = client.storage.from_(bucket).create_signed_url(storage_path, 604800)
            url = signed.get("signedURL") or signed.get("signedUrl")
            if not url:
                raise RuntimeError(f"Could not create signed URL for {label.upper()}")
            artifacts[label] = {"path": storage_path, "download_url": url}

        _update_job(client, job_id, {
            "status": "completed", "current_phase": "completed", "progress_percent": 100,
            "result": {"artifacts": artifacts},
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as exc:
        _update_job(client, job_id, {
            "status": "failed", "current_phase": "failed",
            "error_message": str(exc)[:2000],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        raise

@app.function(
    image=modal.Image.debian_slim(python_version="3.12").pip_install("fastapi>=0.115.0"),
    secrets=[modal.Secret.from_name("opendraft-runtime")],
)
@modal.fastapi_endpoint(method="POST", label="submit")
async def submit(request: Request):
    """Authenticated dispatch endpoint called by the Vercel API."""
    expected = os.environ.get("MODAL_API_TOKEN", "")
    supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not expected or not supplied or supplied != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        payload = await request.json()
        job_id, request_data = payload["job_id"], payload["request"]
        if not isinstance(job_id, str) or not isinstance(request_data, dict):
            raise ValueError("Invalid job payload")
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid job payload")
    call = run_generation.spawn(job_id, request_data)
    return {"accepted": True, "job_id": job_id, "call_id": call.object_id}
