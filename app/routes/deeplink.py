import json

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.core.config import get_settings

router = APIRouter(tags=["deeplink"])


def _redirect_page(scheme_url: str) -> str:
    settings = get_settings()
    store_buttons = ""
    if settings.android_package_name:
        android_url = (
            f"https://play.google.com/store/apps/details?id={settings.android_package_name}"
        )
        store_buttons += f'<a href="{android_url}">Google Play에서 다운로드</a>'
    if settings.apple_app_store_id:
        ios_url = f"https://apps.apple.com/app/id{settings.apple_app_store_id}"
        store_buttons += f'<a href="{ios_url}">App Store에서 다운로드</a>'

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Liv-ay</title>
<style>
  body {{ font-family: sans-serif; text-align: center; padding: 48px 16px; }}
  #fallback {{ display: none; margin-top: 24px; }}
  #fallback a {{ display: block; margin: 12px auto; max-width: 280px; padding: 12px;
                 border-radius: 8px; background: #333; color: #fff; text-decoration: none; }}
</style>
</head>
<body>
  <p>Liv-ay 앱으로 이동 중...</p>
  <div id="fallback">
    <p>앱이 열리지 않는다면 설치 후 다시 시도해주세요.</p>
    {store_buttons}
  </div>
  <script>
    window.location.href = {json.dumps(scheme_url)};
    setTimeout(function () {{
      document.getElementById('fallback').style.display = 'block';
    }}, 1500);
  </script>
</body>
</html>"""


@router.get("/play/{content_id}", response_class=HTMLResponse)
async def play_redirect(content_id: str):
    return _redirect_page(f"livay://play/{content_id}")


@router.get("/multi/{content_id}", response_class=HTMLResponse)
async def multi_redirect(content_id: str):
    return _redirect_page(f"livay://multi/{content_id}")
