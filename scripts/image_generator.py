"""Topic-driven AI image generation client + local asset fallback (pure Python 3 stdlib).

- When IMAGE_GEN_API_KEY is configured and dry_run=False, calls an OpenAI-compatible
  /images/generations endpoint (SiliconFlow FLUX, OpenAI Images, etc.) using the
  title-matched cinematic poster image_prompt.
- Otherwise (unconfigured key, API error, or dry_run=True):
  1. Uses fallback_image_path (from --assets-dir) as inline Base64 data URI if present;
  2. Otherwise returns source="editorial_typography" (data_uri=None) so card_renderer.py
     renders clean typography without injecting jarring placeholder graphics.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def image_file_to_data_uri(image_path: Path | str | None) -> str | None:
    """Read a local image file and encode it as an inline Base64 data URI."""
    if not image_path:
        return None
    path = Path(image_path)
    if not path.is_file():
        return None
    mime = IMAGE_MIME_TYPES.get(path.suffix.lower())
    if not mime:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def discover_local_assets(assets_dir: Path | str | None) -> dict[str, Any]:
    """Discover optional logo.*, portrait, and landscape hero image paths from a local directory."""
    if not assets_dir:
        return {
            "logo": None,
            "portrait": None,
            "landscape": None,
            "images": [],
            "logo_path": None,
            "hero_paths": [],
        }
    directory = Path(assets_dir)
    if not directory.is_dir():
        return {
            "logo": None,
            "portrait": None,
            "landscape": None,
            "images": [],
            "logo_path": None,
            "hero_paths": [],
        }

    logo_candidates: list[Path] = []
    hero_candidates: list[Path] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in IMAGE_MIME_TYPES:
            continue
        if entry.stem.lower().startswith("logo"):
            logo_candidates.append(entry)
        else:
            hero_candidates.append(entry)

    hero_candidates.sort(
        key=lambda p: (0 if p.stem.lower().startswith("hero") else 1, p.name.lower())
    )

    logo_path = logo_candidates[0] if logo_candidates else None

    def _is_landscape_name(p: Path) -> bool:
        name = p.stem.lower()
        return any(k in name for k in ("landscape", "wide", "banner"))

    def _is_portrait_name(p: Path) -> bool:
        name = p.stem.lower()
        if _is_landscape_name(p):
            return False
        return any(k in name for k in ("hero_00", "portrait", "poster"))

    landscape_path = next((p for p in hero_candidates if _is_landscape_name(p)), None)
    if landscape_path is None and hero_candidates:
        landscape_path = hero_candidates[0]

    portrait_path = next((p for p in hero_candidates if _is_portrait_name(p)), None)
    if portrait_path is None:
        portrait_path = next((p for p in hero_candidates if not _is_landscape_name(p)), None)
    if portrait_path is None and hero_candidates:
        portrait_path = hero_candidates[0]

    return {
        "logo": logo_path,
        "portrait": portrait_path,
        "landscape": landscape_path,
        "images": hero_candidates,
        "logo_path": logo_path,
        "hero_paths": hero_candidates,
    }


def _normalize_reference_image_uri(reference_image_data_uri: str | None) -> str | None:
    raw = (reference_image_data_uri or "").strip()
    if not raw:
        return None
    lower = raw.lower()
    if lower.startswith("https://"):
        return raw
    if lower.startswith("data:image/"):
        comma_idx = raw.find(",")
        if comma_idx > 0:
            header = raw[:comma_idx].lower()
            return header + raw[comma_idx:]
    return None


def build_image_api_payload(
    api_url: str,
    model: str,
    image_prompt: str,
    aspect: str = "portrait",
    reference_image_data_uri: str | None = None,
) -> dict[str, Any]:
    """Build provider-specific /images/generations payload (Volcengine Seedream / SiliconFlow / OpenAI)."""
    url_lower = (api_url or "").lower()
    model_lower = (model or "").lower()
    if "volces.com" in url_lower or "seedream" in model_lower:
        if aspect == "video_portrait":
            size = "1152x2048"
        elif aspect == "video_landscape":
            size = "1920x1080"
        elif aspect == "portrait":
            size = "1728x2304"
        else:
            size = "2560x1440"
        payload: dict[str, Any] = {
            "model": model,
            "prompt": image_prompt,
            "size": size,
            "response_format": "url",
            "watermark": False,
        }
        ref_uri = _normalize_reference_image_uri(reference_image_data_uri)
        if ref_uri:
            payload["image"] = ref_uri
        return payload

    if "siliconflow" in url_lower:
        if aspect == "video_portrait":
            size = "720x1280"
        elif aspect == "video_landscape":
            size = "1280x720"
        elif aspect == "portrait":
            size = "768x1024"
        else:
            size = "1024x576"
        return {
            "model": model,
            "prompt": image_prompt,
            "image_size": size,
        }
    if aspect == "video_portrait":
        size = "1024x1792"
    elif aspect == "video_landscape":
        size = "1792x1024"
    elif aspect == "portrait":
        size = "768x1024"
    else:
        size = "1024x576"
    return {
        "model": model,
        "prompt": image_prompt,
        "size": size,
        "n": 1,
    }


_DOMESTIC_DIRECT_HOST_SUFFIXES: tuple[str, ...] = (
    "volces.com",
    "volcengine.com",
    "siliconflow.cn",
    "aliyuncs.com",
    "deepseek.com",
)


def _should_bypass_proxy(url: str) -> bool:
    """Bypass overseas HTTP_PROXY/HTTPS_PROXY for domestic CN AI APIs & TOS image CDNs."""
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return False
    return any(host == suf or host.endswith("." + suf) for suf in _DOMESTIC_DIRECT_HOST_SUFFIXES)


def _urlopen_smart(req_or_url: Any, *, timeout: int = 90) -> Any:
    target_url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    if _should_bypass_proxy(target_url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req_or_url, timeout=timeout)
    return urllib.request.urlopen(req_or_url, timeout=timeout)


def _format_http_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace").strip().replace("\n", " ")[:240]
        except Exception:
            body = ""
        return f"HTTP {exc.code}: {body or exc.reason}"
    return str(exc)


def _is_real_image_secret(val: str) -> bool:
    s = str(val or "").strip()
    return bool(s) and not s.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_"))


def resolve_image_credentials() -> tuple[str, str, str]:
    """Resolve (api_key, api_url, model): explicit IMAGE_GEN_API_KEY wins; else fallback to SG_GATEWAY_URL + SG_GATEWAY_TOKEN."""
    explicit_key = os.environ.get("IMAGE_GEN_API_KEY", "").strip()
    if _is_real_image_secret(explicit_key):
        api_url = (
            os.environ.get("IMAGE_GEN_API_URL", "https://api.siliconflow.cn/v1/images/generations").strip()
            or "https://api.siliconflow.cn/v1/images/generations"
        )
        model = (
            os.environ.get("IMAGE_GEN_MODEL", "black-forest-labs/FLUX.1-schnell").strip()
            or "black-forest-labs/FLUX.1-schnell"
        )
        return explicit_key, api_url, model

    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    gw_url = os.environ.get("SG_GATEWAY_URL", "").strip()
    if _is_real_image_secret(gw_token) and gw_url.lower().startswith(("http://", "https://")):
        base = gw_url.rstrip("/")
        v1_base = base if base.lower().endswith("/v1") else f"{base}/v1"
        api_url = f"{v1_base}/images/generations"
        model = (
            os.environ.get("IMAGE_GEN_MODEL", "doubao-seedream-5-5-261028").strip()
            or "doubao-seedream-5-5-261028"
        )
        return gw_token, api_url, model

    return "", "", ""


def _call_image_gen_api(
    image_prompt: str,
    out_path: Path,
    *,
    aspect: str,
    reference_image_data_uri: str | None = None,
    timeout: int = 90,
    api_url_override: str | None = None,
    api_key_override: str | None = None,
    model_override: str | None = None,
    source_tag: str = "ai_api",
) -> dict[str, Any]:
    resolved_key, resolved_url, resolved_model = resolve_image_credentials()
    api_key = (api_key_override if api_key_override is not None else resolved_key).strip()
    api_url = (
        api_url_override
        if api_url_override is not None
        else (resolved_url or os.environ.get("IMAGE_GEN_API_URL", "https://api.siliconflow.cn/v1/images/generations"))
    ).strip()
    model = (
        model_override
        if model_override is not None
        else (
            resolved_model
            or os.environ.get("IMAGE_GEN_MODEL", "black-forest-labs/FLUX.1-schnell").strip()
            or "black-forest-labs/FLUX.1-schnell"
        )
    ).strip()

    payload = build_image_api_payload(
        api_url,
        model,
        image_prompt,
        aspect,
        reference_image_data_uri=reference_image_data_uri,
    )

    req = urllib.request.Request(
        api_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with _urlopen_smart(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    item = (data.get("data") or data.get("images") or [{}])[0]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if item.get("b64_json"):
        out_path.write_bytes(base64.b64decode(item["b64_json"]))
    elif item.get("url"):
        with _urlopen_smart(str(item["url"]), timeout=timeout) as img_resp:
            out_path.write_bytes(img_resp.read())
    else:
        raise RuntimeError("Image API response contained neither b64_json nor url")

    data_uri = image_file_to_data_uri(out_path)
    if not data_uri:
        raise RuntimeError(f"Failed to encode generated image: {out_path}")
    return {"source": source_tag, "data_uri": data_uri, "path": str(out_path)}


def generate_topic_visual(
    image_prompt: str,
    out_path: Path,
    *,
    aspect: str = "portrait",
    dry_run: bool = False,
    fallback_image_path: Path | str | None = None,
    reference_image_data_uri: str | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    """Generate a title-matched hero visual via primary AI API, optional fallback AI API, local asset, or typography."""
    api_key, _, _ = resolve_image_credentials()
    if not dry_run and api_key:
        try:
            return _call_image_gen_api(
                image_prompt=image_prompt,
                out_path=out_path,
                aspect=aspect,
                reference_image_data_uri=reference_image_data_uri,
                timeout=timeout,
            )
        except (urllib.error.URLError, OSError, RuntimeError, ValueError, KeyError) as exc:
            if reference_image_data_uri:
                print(
                    f"[SG-44] Image API with reference image failed ({_format_http_error(exc)}), retrying pure text-to-image.",
                    file=sys.stderr,
                )
                try:
                    return _call_image_gen_api(
                        image_prompt=image_prompt,
                        out_path=out_path,
                        aspect=aspect,
                        reference_image_data_uri=None,
                        timeout=timeout,
                    )
                except (urllib.error.URLError, OSError, RuntimeError, ValueError, KeyError) as exc2:
                    print(
                        f"[SG-12] Primary Image API unavailable ({_format_http_error(exc2)}), trying fallback.",
                        file=sys.stderr,
                    )
            else:
                print(
                    f"[SG-12] Primary Image API unavailable ({_format_http_error(exc)}), trying fallback.",
                    file=sys.stderr,
                )

    fb_key = os.environ.get("IMAGE_GEN_FALLBACK_API_KEY", "").strip()
    fb_url = os.environ.get("IMAGE_GEN_FALLBACK_API_URL", "").strip()
    fb_model = os.environ.get("IMAGE_GEN_FALLBACK_MODEL", "black-forest-labs/FLUX.1-schnell").strip()
    if not dry_run and fb_key and not fb_key.startswith("REPLACE_WITH") and fb_url:
        try:
            return _call_image_gen_api(
                image_prompt=image_prompt,
                out_path=out_path,
                aspect=aspect,
                reference_image_data_uri=None,
                timeout=timeout,
                api_url_override=fb_url,
                api_key_override=fb_key,
                model_override=fb_model,
                source_tag="ai_api_fallback",
            )
        except (urllib.error.URLError, OSError, RuntimeError, ValueError, KeyError) as exc_fb:
            print(
                f"[SG-12] Fallback Image API unavailable ({_format_http_error(exc_fb)}), falling back to local asset / clean typography.",
                file=sys.stderr,
            )

    if fallback_image_path:
        data_uri = image_file_to_data_uri(fallback_image_path)
        if data_uri:
            return {
                "source": "local_asset",
                "data_uri": data_uri,
                "path": str(Path(fallback_image_path)),
            }

    return {"source": "editorial_typography", "data_uri": None, "path": None}
