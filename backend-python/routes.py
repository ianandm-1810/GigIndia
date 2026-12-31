from fastapi import APIRouter

from api_admin import router as admin_router
from api_core import router as core_router
from api_insights import router as insights_router
from api_social import router as social_router
from api_uploads import router as uploads_router

router = APIRouter()
router.include_router(core_router)
router.include_router(social_router)
router.include_router(uploads_router)
router.include_router(admin_router)
router.include_router(insights_router)
