"""Configuration endpoints expose preferences and credential sources."""

from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Request

from typbook.diagnostics import doctor_report
from typbook.domain.errors import RenderError
from typbook.domain.languages import TARGET_LANGUAGES, publication_labels
from typbook.renderer.typst_compiler import find_compiler
from typbook.web.state import OCR_PROFILES, PROVIDERS, ConfigPatch

router = APIRouter(prefix="/api")


def _profiles(config):
    try:
        find_compiler(config["typst_path"] or None)
        typst_available = True
    except (RenderError, OSError, ValueError):
        typst_available = False
    return {
        **config,
        "publication_labels": {lang: asdict(publication_labels(lang)) for lang in TARGET_LANGUAGES},
        "typst_available": typst_available,
        "providers": {
            name: {field: item[field] for field in ("base_url", "fast_model", "smart_model")}
            for name, item in PROVIDERS.items()
        },
        "ocr_profiles": {
            name: {"ocr_base_url": url, "ocr_model": model}
            for name, (url, model, _) in OCR_PROFILES.items()
        },
    }


@router.get("/doctor")
def get_doctor(request: Request):
    workbench = request.app.state.workbench
    prefs = workbench.config.preferences(discover_typst=False)
    return doctor_report(
        workbench.workspace, environ=workbench.config.environ, memory_db=request.app.state.memory_db,
        typst_path=prefs["typst_path"], font_paths=prefs["font_paths"],
    )


@router.get("/config")
def get_config(request: Request):
    return _profiles(request.app.state.workbench.config.public())


@router.patch("/config")
def patch_config(request: Request, payload: ConfigPatch):
    try:
        return _profiles(request.app.state.workbench.config.update(payload))
    except ValueError:
        raise HTTPException(422, "Use dedicated fields for API credentials") from None
    except OSError:
        raise HTTPException(500, "Could not save workbench preferences") from None
