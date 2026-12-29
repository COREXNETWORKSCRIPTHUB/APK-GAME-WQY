import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.request
import urllib.error
import uuid
import xml.sax.saxutils as saxutils
import zipfile
import zlib
from pathlib import Path
from flask import Flask, jsonify, request, send_file, send_from_directory

try:
    from PIL import Image
except ImportError:
    Image = None

app = Flask(__name__, static_folder="static", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

ANDROID_HOME = os.environ.get("ANDROID_HOME", "/opt/android-sdk")
BUILD_TOOLS_VERSION = os.environ.get("BUILD_TOOLS_VERSION", "34.0.0")
PLATFORM_VERSION = os.environ.get("PLATFORM_VERSION", "android-34")
KEYSTORE_PATH = os.environ.get("KEYSTORE_PATH", "/opt/keys/wqy-release.keystore")
KEYSTORE_PASS = os.environ.get("KEYSTORE_PASS", "wqyandroid")
KEY_ALIAS = os.environ.get("KEY_ALIAS", "wqykey")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview").strip()

BUILD_TOOLS_DIR = Path(ANDROID_HOME) / "build-tools" / BUILD_TOOLS_VERSION
ANDROID_JAR = Path(ANDROID_HOME) / "platforms" / PLATFORM_VERSION / "android.jar"

DATA_DIR = Path("/app/data")
APPS_DIR = DATA_DIR / "apps"
DB_PATH = DATA_DIR / "apps.json"
APPS_DIR.mkdir(parents=True, exist_ok=True)


def load_apps():
    if not DB_PATH.exists():
        return []
    try:
        return json.loads(DB_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_apps(items):
    DB_PATH.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def sanitize_pkg_segment(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    if not cleaned:
        cleaned = "voboapp"
    if cleaned[0].isdigit():
        cleaned = "a" + cleaned
    return cleaned[:24]


def sanitize_file_slug(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return cleaned[:32] or "vobo-app"


def sanitize_version(ver: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]", "", (ver or "").strip())
    return cleaned[:20] or "1.0.0"


def compute_version_code(ver: str) -> int:
    nums = [int(x) for x in re.findall(r"\d+", ver)[:3]]
    while len(nums) < 3:
        nums.append(0)
    return max(1, min(nums[0] * 10000 + nums[1] * 100 + nums[2], 2147483647))


def hex_to_rgb(h: str, fallback=(99, 102, 241)):
    h = (h or "").strip().lstrip("#")
    if len(h) == 6:
        try:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except ValueError:
            pass
    return fallback


def detect_theme(prompt_text: str) -> dict:
    kw = (prompt_text or "").lower()
    if any(k in kw for k in ("space", "galaxy", "อวกาศ", "ดาว", "ม่วง")):
        return {"sky1": "#030014", "sky2": "#312e81", "accent": "#c084fc", "c1": "#7c3aed", "c2": "#38bdf8", "shape": "diamond"}
    if any(k in kw for k in ("fire", "lava", "ไฟ", "แดง", "มังกร")):
        return {"sky1": "#1c0707", "sky2": "#7c2d12", "accent": "#fb923c", "c1": "#ef4444", "c2": "#f59e0b", "shape": "circle"}
    if any(k in kw for k in ("ocean", "water", "ทะเล", "น้ำ", "ฟ้า")):
        return {"sky1": "#041628", "sky2": "#0c4a6e", "accent": "#22d3ee", "c1": "#06b6d4", "c2": "#3b82f6", "shape": "circle"}
    if any(k in kw for k in ("forest", "nature", "ป่า", "เขียว")):
        return {"sky1": "#052e16", "sky2": "#14532d", "accent": "#4ade80", "c1": "#16a34a", "c2": "#84cc16", "shape": "diamond"}
    if any(k in kw for k in ("vpn", "shield", "security", "ปลอดภัย", "เน็ต")):
        return {"sky1": "#04131c", "sky2": "#0f766e", "accent": "#2dd4bf", "c1": "#0d9488", "c2": "#38bdf8", "shape": "square"}
    return {"sky1": "#070b14", "sky2": "#1e293b", "accent": "#38bdf8", "c1": "#6366f1", "c2": "#22d3ee", "shape": "diamond"}


def make_themed_icon(size: int, c1_hex: str, c2_hex: str, shape: str = "diamond") -> bytes:
    c1, c2 = hex_to_rgb(c1_hex, (99, 102, 241)), hex_to_rgb(c2_hex, (34, 211, 238))
    raw_rows = bytearray()
    cx, cy = size / 2.0, size / 2.0
    for y in range(size):
        raw_rows.append(0)
        for x in range(size):
            dx = max(abs(x - cx) - size * 0.30, 0.0)
            dy = max(abs(y - cy) - size * 0.30, 0.0)
            if dx * dx + dy * dy > (size * 0.16) ** 2:
                raw_rows.extend((0, 0, 0, 0))
                continue
            t = (x + y) / (2.0 * size)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)

            ax, ay = abs(x - cx), abs(y - cy)
            if shape == "circle":
                inside = (ax * ax + ay * ay) < (size * 0.22) ** 2
            elif shape == "square":
                inside = max(ax, ay) < size * 0.19
            else:
                inside = (ax + ay) < size * 0.26
            if inside:
                r, g, b = 255, 255, 255
            raw_rows.extend((r, g, b, 255))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
        + chunk(b"IEND", b"")
    )


def convert_to_icon_png(raw_bytes: bytes, size: int = 192):
    if not Image:
        return None
    try:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
        w, h = img.size
        m = min(w, h)
        img = img.crop(((w - m) // 2, (h - m) // 2, (w + m) // 2, (h + m) // 2)).resize((size, size), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return None


def generate_with_ai(app_name: str, app_version: str, prompt_text: str, perms: dict, has_uploaded_icon: bool):
    if not GEMINI_API_KEY:
        return None, None, "no_api_key"

    perm_instructions = []
    if perms["overlay"]:
        perm_instructions.append("- Provide a working button that calls window.VOBO && window.VOBO.requestOverlay() to request Display Over Other Apps permission.")
    if perms["vpn"]:
        perm_instructions.append("- Provide a working button that calls window.VOBO && window.VOBO.requestVpn() to request real Android VPN permission.")
    if perms["settings"]:
        perm_instructions.append("- Provide a working button that calls window.VOBO && window.VOBO.requestWriteSettings() to request Modify System Settings permission.")

    icon_hint = 'The app icon image is available at file path: app_icon.png (use <img src="app_icon.png"> in header).' if has_uploaded_icon else ""
    perm_text = "\n".join(perm_instructions) if perm_instructions else "- None"
    user_cmd = prompt_text or "สร้างแอปอเนกประสงค์ที่มีปุ่มใช้งานได้จริง"

    system_prompt = (
        "You are VOBO Android App Builder.\n"
        "Create a complete, polished, self-contained single-file mobile HTML/CSS/JS app (Thai UI) that runs offline inside Android WebView.\n"
        f"App Name: {app_name}\n"
        f"Version: {app_version}\n"
        f"User Command: {user_cmd}\n"
        f"{icon_hint}\n"
        "Enabled Android Permission Bridges:\n"
        f"{perm_text}\n\n"
        "Return ONLY valid JSON (no markdown fences) with these exact keys:\n"
        "{\n"
        '  "icon_color_1": "#RRGGBB",\n'
        '  "icon_color_2": "#RRGGBB",\n'
        '  "icon_shape": "diamond" | "circle" | "square",\n'
        '  "html": "<!DOCTYPE html>...complete working interactive app..."\n'
        "}\n"
        "Rules for html:\n"
        "- Zero external CDN dependencies (inline CSS & JS only, works offline in WebView).\n"
        "- Mobile-first, responsive, touch-friendly buttons, dark or theme-matched stylish UI.\n"
        "- Every button MUST have real working JavaScript logic (never alert()/confirm()/prompt()).\n"
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": system_prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["candidates"][0]["content"]["parts"][0]["text"].strip()
        text = re.sub(r"^```json\s*|\s*```$", "", text).strip()
        parsed = json.loads(text)
        html = parsed.get("html", "")
        if "<!doctype html" in html.lower() or "<html" in html.lower():
            colors = (
                parsed.get("icon_color_1", "#6366f1"),
                parsed.get("icon_color_2", "#22d3ee"),
                parsed.get("icon_shape", "diamond"),
            )
            return html, colors, "ai"
        return None, None, "ai_invalid_html"
    except urllib.error.HTTPError as e:
        return None, None, f"ai_http_{e.code}"
    except Exception:
        return None, None, "ai_error"


def build_fallback_html(app_name, app_version, prompt_text, android_label, perms, theme, has_icon) -> str:
    safe_name = saxutils.escape(app_name)
    safe_ver = saxutils.escape(app_version)
    safe_prompt = saxutils.escape(prompt_text or "แอปสร้างจาก VOBO")
    icon_tag = '<img src="app_icon.png" style="width:72px;height:72px;border-radius:18px;margin-bottom:12px;object-fit:cover;border:2px solid rgba(255,255,255,0.2);" />' if has_icon else ""

    perm_buttons = ""
    if perms["overlay"]:
        perm_buttons += '<button class="pbtn" onclick="if(window.VOBO)window.VOBO.requestOverlay()">ขอสิทธิ์แสดงทับแอปอื่น</button>'
    if perms["vpn"]:
        perm_buttons += '<button class="pbtn" onclick="if(window.VOBO)window.VOBO.requestVpn()">ขอสิทธิ์ VPN</button>'
    if perms["settings"]:
        perm_buttons += '<button class="pbtn" onclick="if(window.VOBO)window.VOBO.requestWriteSettings()">ขอสิทธิ์แก้ไขระบบ</button>'

    return f"""<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no" />
<title>{safe_name}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    min-height: 100vh; background: linear-gradient(160deg, {theme["sky1"]}, {theme["sky2"]});
    color: #f8fafc; font-family: system-ui, sans-serif;
    display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 20px; text-align: center;
  }}
  .card {{
    width: 100%; max-width: 390px; background: rgba(15,23,42,0.82);
    border: 1px solid rgba(255,255,255,0.14); border-radius: 22px; padding: 24px;
  }}
  h1 {{ font-size: 25px; color: {theme["accent"]}; margin-bottom: 4px; }}
  .meta {{ font-size: 12px; color: #94a3b8; margin-bottom: 14px; }}
  .prompt {{
    background: rgba(2,6,23,0.65); border-radius: 12px; padding: 12px;
    font-size: 13px; color: #e2e8f0; margin-bottom: 14px; word-break: break-word;
  }}
  .mainbtn {{
    width: 100%; padding: 12px; border: none; border-radius: 12px;
    background: rgba(2,6,23,0.65); border-radius: 12px; padding: 12px;
    font-size: 13px; color: #e2e8f0; margin-bottom: 14px; word-break: break-word;
  }}
  .mainbtn {{
    width: 100%; padding: 12px; border: none; border-radius: 12px;
    background: {theme["accent"]}; color: #020617; font-weight: 800; font-size: 15px; margin-bottom: 8px;
  }}
  .pbtn {{
    width: 100%; padding: 10px; border: 1px solid rgba(255,255,255,0.2); border-radius: 10px;
    background: rgba(30,41,59,0.9); color: #6ee7b7; font-weight: 700; font-size: 13px; margin-top: 6px;
  }}
</style>
</head>
<body>
  <div class="card">
    {icon_tag}
    <h1>{safe_name}</h1>
    <div class="meta">v{safe_ver} • {saxutils.escape(android_label)}</div>
    <div class="prompt">{safe_prompt}</div>
    <button class="mainbtn" onclick="document.getElementById('msg').textContent='ทำงานปกติ • ' + new Date().toLocaleTimeString()">ทดสอบปุ่มใช้งาน</button>
    {perm_buttons}
    <p id="msg" style="margin-top:12px;font-size:13px;color:#fcd34d;"></p>
  </div>
</body>
</html>
"""


def run_cmd(cmd):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed: {res.stderr or res.stdout}")


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "android_sdk": ANDROID_JAR.exists(), "ai_enabled": bool(GEMINI_API_KEY)})


@app.route("/", methods=["GET"])
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/apps", methods=["GET"])
def list_apps():
    return jsonify(load_apps())


@app.route("/api/icon/<app_id>", methods=["GET"])
def get_icon(app_id):
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", app_id)
    path = APPS_DIR / f"{safe_id}.png"
    if not path.exists():
        return jsonify({"error": "Not found"}), 404
    return send_file(path, mimetype="image/png")


@app.route("/api/download/<app_id>", methods=["GET"])
def download_apk(app_id):
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", app_id)
    item = next((x for x in load_apps() if x["id"] == safe_id), None)
    path = APPS_DIR / f"{safe_id}.apk"
    if not item or not path.exists():
        return jsonify({"error": "ไม่พบไฟล์ APK"}), 404
    return send_file(path, as_attachment=True, download_name=item["fileName"], mimetype="application/vnd.android.package-archive")


@app.route("/api/build", methods=["POST"])
def build_apk():
    prompt_text = str(request.form.get("prompt", "")).strip()[:500]
    app_name = str(request.form.get("appName", "")).strip()[:40]
    app_version = sanitize_version(str(request.form.get("appVersion", "1.0.0")))
    android_label = str(request.form.get("androidLabel", "Android 14 (API 34)")).strip()[:40]
    try:
        min_sdk = max(24, min(34, int(request.form.get("androidApi", 24))))
    except (TypeError, ValueError):
        min_sdk = 24

    perms = {
        "overlay": request.form.get("allowOverlay") == "1",
        "vpn": request.form.get("allowVpn") == "1",
        "settings": request.form.get("allowWriteSettings") == "1",
    }

    if not app_name:
        return jsonify({"error": "กรุณากรอกชื่อแอป"}), 400
    if not ANDROID_JAR.exists() or not BUILD_TOOLS_DIR.exists():
        return jsonify({"error": "Android SDK ยังไม่พร้อมบนเซิร์ฟเวอร์"}), 500

    theme = detect_theme(prompt_text)
    pkg_suffix = sanitize_pkg_segment(app_name)
    package_name = f"com.vobo.{pkg_suffix}"
    version_code = compute_version_code(app_version)
    app_id = uuid.uuid4().hex[:12]
    apk_filename = f"{sanitize_file_slug(app_name)}-v{app_version}.apk"

    icon_file = request.files.get("iconImage")
    uploaded_icon_bytes = convert_to_icon_png(icon_file.read(), 192) if (icon_file and icon_file.filename) else None

    ai_html, ai_colors, build_mode = generate_with_ai(app_name, app_version, prompt_text, perms, bool(uploaded_icon_bytes))

    if uploaded_icon_bytes:
        icon_bytes = uploaded_icon_bytes
    elif ai_colors:
        icon_bytes = make_themed_icon(192, ai_colors[0], ai_colors[1], ai_colors[2])
    else:
        icon_bytes = make_themed_icon(192, theme["c1"], theme["c2"], theme["shape"])

    (APPS_DIR / f"{app_id}.png").write_bytes(icon_bytes)

    perm_lines = ['    <uses-permission android:name="android.permission.INTERNET" />']
    if perms["overlay"]:
        perm_lines.append('    <uses-permission android:name="android.permission.SYSTEM_ALERT_WINDOW" />')
    if perms["vpn"]:
        perm_lines.append('    <uses-permission android:name="android.permission.BIND_VPN_SERVICE" />')
    if perms["settings"]:
        perm_lines.append('    <uses-permission android:name="android.permission.WRITE_SETTINGS" />')
    perms_xml = "\n".join(perm_lines)

    final_html = ai_html if ai_html else build_fallback_html(
        app_name, app_version, prompt_text, android_label, perms, theme, bool(uploaded_icon_bytes)
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="vobo_apk_"))
    try:
        res_dir = tmp_dir / "res"
        (res_dir / "values").mkdir(parents=True)
        (res_dir / "drawable").mkdir(parents=True)
        assets_dir = tmp_dir / "assets"
        assets_dir.mkdir(parents=True)
        src_dir = tmp_dir / "src" / "com" / "vobo" / pkg_suffix
        src_dir.mkdir(parents=True)
        obj_dir = tmp_dir / "obj"
        obj_dir.mkdir(parents=True)
        dex_dir = tmp_dir / "dex"
        dex_dir.mkdir(parents=True)

        (res_dir / "values" / "strings.xml").write_text(
            f'<?xml version="1.0" encoding="utf-8"?><resources><string name="app_name">{saxutils.escape(app_name)}</string></resources>',
            encoding="utf-8",
        )
        (res_dir / "drawable" / "ic_launcher.png").write_bytes(icon_bytes)
        (assets_dir / "app_icon.png").write_bytes(icon_bytes)
        (assets_dir / "app.html").write_text(final_html, encoding="utf-8")

        (tmp_dir / "AndroidManifest.xml").write_text(
            f'<?xml version="1.0" encoding="utf-8"?>\n'
            f'<manifest xmlns:android="http://schemas.android.com/apk/res/android"\n'
            f'    package="{package_name}"\n'
            f'    android:versionCode="{version_code}"\n'
            f'    android:versionName="{saxutils.escape(app_version)}">\n'
            f'    <uses-sdk android:minSdkVersion="{min_sdk}" android:targetSdkVersion="34" />\n'
            f'{perms_xml}\n'
            f'    <application\n'
            f'        android:label="@string/app_name"\n'
            f'        android:icon="@drawable/ic_launcher"\n'
            f'        android:hardwareAccelerated="true"\n'
            f'        android:theme="@android:style/Theme.NoTitleBar.Fullscreen">\n'
            f'        <activity android:name=".MainActivity" android:exported="true">\n'
            f'            <intent-filter>\n'
            f'                <action android:name="android.intent.action.MAIN" />\n'
            f'                <category android:name="android.intent.category.LAUNCHER" />\n'
            f'            </intent-filter>\n'
            f'        </activity>\n'
            f'    </application>\n'
            f'</manifest>\n',
            encoding="utf-8",
        )

        auto_overlay = "true" if perms["overlay"] else "false"
        auto_vpn = "true" if perms["vpn"] else "false"
        auto_settings = "true" if perms["settings"] else "false"

        (src_dir / "MainActivity.java").write_text(
            f"""package {package_name};

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.net.VpnService;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.webkit.JavascriptInterface;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

public class MainActivity extends Activity {{
    private static final int REQ_VPN = 1001;

    public class VoboBridge {{
        @JavascriptInterface
        public void requestOverlay() {{
            runOnUiThread(() -> openOverlayPermission());
        }}
        @JavascriptInterface
        public void requestWriteSettings() {{
            runOnUiThread(() -> openWriteSettingsPermission());
        }}
        @JavascriptInterface
        public void requestVpn() {{
            runOnUiThread(() -> openVpnPermission());
        }}
    }}

    private void openOverlayPermission() {{
        if (Build.VERSION.SDK_INT >= 23 && !Settings.canDrawOverlays(this)) {{
            Intent intent = new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:" + getPackageName()));
            startActivity(intent);
        }}
    }}

    private void openWriteSettingsPermission() {{
        if (Build.VERSION.SDK_INT >= 23 && !Settings.System.canWrite(this)) {{
            Intent intent = new Intent(Settings.ACTION_MANAGE_WRITE_SETTINGS,
                    Uri.parse("package:" + getPackageName()));
            startActivity(intent);
        }}
    }}

    private void openVpnPermission() {{
        Intent intent = VpnService.prepare(this);
        if (intent != null) {{
            startActivityForResult(intent, REQ_VPN);
        }}
    }}

    @Override
    protected void onCreate(Bundle savedInstanceState) {{
        super.onCreate(savedInstanceState);
        WebView webView = new WebView(this);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(true);
        webView.addJavascriptInterface(new VoboBridge(), "VOBO");
        webView.setWebViewClient(new WebViewClient());
        webView.loadUrl("file:///android_asset/app.html");
        setContentView(webView);

        if ({auto_overlay}) openOverlayPermission();
        if ({auto_settings}) openWriteSettingsPermission();
        if ({auto_vpn}) openVpnPermission();
    }}
}}
""",
            encoding="utf-8",
        )

        aapt2 = str(BUILD_TOOLS_DIR / "aapt2")
        d8 = str(BUILD_TOOLS_DIR / "d8")
        zipalign = str(BUILD_TOOLS_DIR / "zipalign")
        apksigner = str(BUILD_TOOLS_DIR / "apksigner")

        compiled_res = tmp_dir / "compiled_res.zip"
        unsigned_apk = tmp_dir / "unsigned.apk"
        aligned_apk = tmp_dir / "aligned.apk"
        saved_apk = APPS_DIR / f"{app_id}.apk"

        run_cmd([aapt2, "compile", "--dir", str(res_dir), "-o", str(compiled_res)])
        run_cmd([
            aapt2, "link", "-o", str(unsigned_apk), "-I", str(ANDROID_JAR),
            "--manifest", str(tmp_dir / "AndroidManifest.xml"),
            "-A", str(assets_dir), "--java", str(tmp_dir / "src"), str(compiled_res),
        ])
        java_files = [str(p) for p in (tmp_dir / "src").rglob("*.java")]
        run_cmd(["javac", "--release", "11", "-cp", str(ANDROID_JAR), "-d", str(obj_dir), *java_files])
        class_files = [str(p) for p in obj_dir.rglob("*.class")]
        run_cmd([d8, "--lib", str(ANDROID_JAR), "--output", str(dex_dir), *class_files])
        with zipfile.ZipFile(unsigned_apk, "a", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(dex_dir / "classes.dex", "classes.dex")
        run_cmd([zipalign, "-f", "4", str(unsigned_apk), str(aligned_apk)])
        run_cmd([
            apksigner, "sign", "--ks", KEYSTORE_PATH,
            "--ks-pass", f"pass:{KEYSTORE_PASS}", "--key-pass", f"pass:{KEYSTORE_PASS}",
            "--ks-key-alias", KEY_ALIAS, "--out", str(saved_apk), str(aligned_apk),
        ])

        size_kb = round(saved_apk.stat().st_size / 1024, 1)
        record = {
            "id": app_id,
            "appName": app_name,
            "appVersion": app_version,
            "androidLabel": android_label.replace(" (API " + str(min_sdk) + ")", ""),
            "fileName": apk_filename,
            "sizeKb": size_kb,
            "permissions": perms,
            "buildMode": build_mode,
            "createdAt": int(time.time()),
        }
        apps = load_apps()
        apps.append(record)
        save_apps(apps)

        return jsonify({"ok": True, "app": record})
    except Exception as exc:
        return jsonify({"error": f"Build failed: {exc}"}), 500
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
