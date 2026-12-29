import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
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


def detect_theme(prompt_text: str) -> dict:
    kw = (prompt_text or "").lower()
    if any(k in kw for k in ("space", "galaxy", "อวกาศ", "ดาว", "ม่วง")):
        return {"sky1": "#030014", "sky2": "#312e81", "accent": "#c084fc", "c1": (124, 58, 237), "c2": (56, 189, 248)}
    if any(k in kw for k in ("fire", "lava", "ไฟ", "แดง", "มังกร")):
        return {"sky1": "#1c0707", "sky2": "#7c2d12", "accent": "#fb923c", "c1": (239, 68, 68), "c2": (245, 158, 11)}
    if any(k in kw for k in ("ocean", "water", "ทะเล", "น้ำ", "ฟ้า")):
        return {"sky1": "#041628", "sky2": "#0c4a6e", "accent": "#22d3ee", "c1": (6, 182, 212), "c2": (59, 130, 246)}
    if any(k in kw for k in ("forest", "nature", "ป่า", "เขียว")):
        return {"sky1": "#052e16", "sky2": "#14532d", "accent": "#4ade80", "c1": (22, 163, 74), "c2": (132, 204, 22)}
    return {"sky1": "#070b14", "sky2": "#1e293b", "accent": "#38bdf8", "c1": (99, 102, 241), "c2": (34, 211, 238)}


def make_default_icon(size: int, theme: dict) -> bytes:
    c1, c2 = theme["c1"], theme["c2"]
    raw_rows = bytearray()
    cx, cy = size / 2.0, size / 2.0
    for y in range(size):
        raw_rows.append(0)
        for x in range(size):
            t = (x + y) / (2.0 * size)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)
            if abs(x - cx) + abs(y - cy) < size * 0.18:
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


def build_app_html(app_name, app_version, prompt_text, android_label, perms, theme) -> str:
    safe_name = saxutils.escape(app_name)
    safe_ver = saxutils.escape(app_version)
    safe_prompt = saxutils.escape(prompt_text or "แอปสร้างจาก VOBO")
    perm_badges = []
    if perms["overlay"]:
        perm_badges.append("แสดงทับแอปอื่น: เปิด")
    if perms["vpn"]:
        perm_badges.append("VPN: เปิด")
    if perms["settings"]:
        perm_badges.append("แก้ไขระบบ: เปิด")
    perm_html = " • ".join(perm_badges) if perm_badges else "ไม่มีสิทธิ์พิเศษเพิ่มเติม"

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
    display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 24px; text-align: center;
  }}
  .card {{
    width: 100%; max-width: 380px; background: rgba(15,23,42,0.78);
    border: 1px solid rgba(255,255,255,0.14); border-radius: 20px; padding: 24px;
  }}
  h1 {{ font-size: 26px; color: {theme["accent"]}; margin-bottom: 6px; }}
  .meta {{ font-size: 13px; color: #94a3b8; margin-bottom: 14px; }}
  .prompt {{
    background: rgba(2,6,23,0.65); border-radius: 12px; padding: 12px;
    font-size: 14px; color: #e2e8f0; margin-bottom: 14px; word-break: break-word;
  }}
  .perms {{ font-size: 12px; color: #6ee7b7; margin-bottom: 18px; }}
  button {{
    width: 100%; padding: 12px; border: none; border-radius: 12px;
    background: {theme["accent"]}; color: #020617; font-weight: 800; font-size: 15px;
  }}
</style>
</head>
<body>
  <div class="card">
    <h1>{safe_name}</h1>
    <div class="meta">v{safe_ver} • {saxutils.escape(android_label)}</div>
    <div class="prompt">{safe_prompt}</div>
    <div class="perms">{perm_html}</div>
    <button onclick="document.getElementById('msg').textContent='แอป {safe_name} พร้อมใช้งานแล้ว!'">เริ่มต้นใช้งาน</button>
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
    return jsonify({"status": "ok", "android_sdk": ANDROID_JAR.exists()})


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
    apps = load_apps()
    item = next((x for x in apps if x["id"] == safe_id), None)
    path = APPS_DIR / f"{safe_id}.apk"
    if not item or not path.exists():
        return jsonify({"error": "ไม่พบไฟล์ APK"}), 404
    return send_file(
        path,
        as_attachment=True,
        download_name=item["fileName"],
        mimetype="application/vnd.android.package-archive",
    )


@app.route("/api/build", methods=["POST"])
def build_apk():
    prompt_text = str(request.form.get("prompt", "")).strip()[:300]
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
    icon_bytes = None
    if icon_file and icon_file.filename:
        icon_bytes = convert_to_icon_png(icon_file.read(), 192)
    if not icon_bytes:
        icon_bytes = make_default_icon(192, theme)

    # Save icon permanently for the "แอปที่สร้างแล้ว" list
    (APPS_DIR / f"{app_id}.png").write_bytes(icon_bytes)

    perm_lines = ['    <uses-permission android:name="android.permission.INTERNET" />']
    if perms["overlay"]:
        perm_lines.append('    <uses-permission android:name="android.permission.SYSTEM_ALERT_WINDOW" />')
    if perms["vpn"]:
        perm_lines.append('    <uses-permission android:name="android.permission.BIND_VPN_SERVICE" />')
    if perms["settings"]:
        perm_lines.append('    <uses-permission android:name="android.permission.WRITE_SETTINGS" />')
    perms_xml = "\n".join(perm_lines)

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
        (assets_dir / "app.html").write_text(
            build_app_html(app_name, app_version, prompt_text, android_label, perms, theme),
            encoding="utf-8",
        )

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

        (src_dir / "MainActivity.java").write_text(
            f"""package {package_name};
import android.app.Activity;
import android.os.Bundle;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
public class MainActivity extends Activity {{
    @Override
    protected void onCreate(Bundle savedInstanceState) {{
        super.onCreate(savedInstanceState);
        WebView webView = new WebView(this);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(true);
        webView.setWebViewClient(new WebViewClient());
        webView.loadUrl("file:///android_asset/app.html");
        setContentView(webView);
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
