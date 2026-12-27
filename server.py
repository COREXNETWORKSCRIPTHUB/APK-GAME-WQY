import os
import re
import shutil
import struct
import subprocess
import tempfile
import xml.sax.saxutils as saxutils
import zipfile
import zlib
from pathlib import Path
from flask import Flask, jsonify, request, send_file, send_from_directory, after_this_request

app = Flask(__name__, static_folder="static", static_url_path="")

ANDROID_HOME = os.environ.get("ANDROID_HOME", "/opt/android-sdk")
BUILD_TOOLS_VERSION = os.environ.get("BUILD_TOOLS_VERSION", "34.0.0")
PLATFORM_VERSION = os.environ.get("PLATFORM_VERSION", "android-34")
KEYSTORE_PATH = os.environ.get("KEYSTORE_PATH", "/opt/keys/wqy-release.keystore")
KEYSTORE_PASS = os.environ.get("KEYSTORE_PASS", "wqyandroid")
KEY_ALIAS = os.environ.get("KEY_ALIAS", "wqykey")

BUILD_TOOLS_DIR = Path(ANDROID_HOME) / "build-tools" / BUILD_TOOLS_VERSION
ANDROID_JAR = Path(ANDROID_HOME) / "platforms" / PLATFORM_VERSION / "android.jar"


def sanitize_pkg_segment(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    if not cleaned:
        cleaned = "gameapp"
    if cleaned[0].isdigit():
        cleaned = "g" + cleaned
    return cleaned[:24]


def sanitize_file_slug(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return cleaned[:32] or "app"


def sanitize_version(ver: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]", "", (ver or "").strip())
    return cleaned[:20] or "1.0.0"


def compute_version_code(ver: str) -> int:
    nums = [int(x) for x in re.findall(r"\d+", ver)[:3]]
    while len(nums) < 3:
        nums.append(0)
    code = nums[0] * 10000 + nums[1] * 100 + nums[2]
    return max(1, min(code, 2147483647))


def make_png_icon(size: int, realism: int) -> bytes:
    """Generate a crisp RGBA PNG app icon without external libraries."""
    norm = (realism - 1) / 89.0
    if realism <= 30:
        c1, c2 = (16, 185, 129), (6, 182, 212)
    elif realism <= 65:
        c1, c2 = (6, 182, 212), (99, 102, 241)
    else:
        c1, c2 = (245, 158, 11), (239, 68, 68)

    raw_rows = bytearray()
    cx, cy = size / 2.0, size / 2.0
    radius = size * 0.44
    diamond_r = size * (0.24 + norm * 0.04)

    for y in range(size):
        raw_rows.append(0)
        for x in range(size):
            dx = max(abs(x - cx) - size * 0.28, 0.0)
            dy = max(abs(y - cy) - size * 0.28, 0.0)
            if dx * dx + dy * dy > (size * 0.18) ** 2:
                raw_rows.extend((0, 0, 0, 0))
                continue

            t = (x + y) / (2.0 * size)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)

            dist_c = abs(x - cx) + abs(y - cy)
            if dist_c < diamond_r * 0.55:
                r, g, b = 248, 250, 252
            elif dist_c < diamond_r:
                r, g, b = 15, 23, 42
            elif (x - cx) ** 2 + (y - cy) ** 2 > radius ** 2:
                r, g, b = int(r * 0.72), int(g * 0.72), int(b * 0.72)

            raw_rows.extend((r, g, b, 255))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def build_game_html(app_name: str, app_version: str, realism: int) -> str:
    safe_name = saxutils.escape(app_name)
    safe_ver = saxutils.escape(app_version)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no" />
<title>{safe_name}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; }}
  body {{ background: #050816; color: #f8fafc; font-family: system-ui, -apple-system, sans-serif; overflow: hidden; touch-action: none; }}
  canvas {{ display: block; width: 100vw; height: 100vh; }}
  .hud {{
    position: fixed; top: 14px; left: 14px; right: 14px;
    display: flex; justify-content: space-between; align-items: center;
    pointer-events: none; z-index: 2;
  }}
  .pill {{
    background: rgba(15, 23, 42, 0.75); border: 1px solid rgba(52, 211, 153, 0.45);
    padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
  }}
  .overlay {{
    position: fixed; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 12px;
    background: rgba(5, 8, 22, 0.72); z-index: 3; text-align: center; padding: 24px;
  }}
  .overlay h1 {{ font-size: 28px; color: #34d399; letter-spacing: 0.04em; }}
  .overlay p {{ color: #cbd5e1; font-size: 14px; }}
  .btn {{
    margin-top: 8px; padding: 12px 28px; border: none; border-radius: 12px;
    background: linear-gradient(90deg, #10b981, #06b6d4); color: #052e16;
    font-weight: 800; font-size: 16px; cursor: pointer;
  }}
</style>
</head>
<body>
  <div class="hud">
    <div class="pill">{safe_name} v{safe_ver} • R{realism}</div>
    <div class="pill" id="score-pill">Score: 0</div>
  </div>
  <div class="overlay" id="start-overlay">
    <h1>{safe_name}</h1>
    <p>Version {safe_ver} • Realism {realism}/90</p>
    <p>แตะหน้าจอหรือลากเพื่อควบคุมคริสตัล เก็บลูกแสงสีฟ้า หลบสิ่งกีดขวางสีแดง</p>
    <button class="btn" id="play-btn">PLAY</button>
  </div>
  <canvas id="game"></canvas>
<script>
(() => {{
  const REALISM = {realism};
  const NORM = (REALISM - 1) / 89;
  const canvas = document.getElementById('game');
  const ctx = canvas.getContext('2d');
  const scorePill = document.getElementById('score-pill');
  const overlay = document.getElementById('start-overlay');
  const playBtn = document.getElementById('play-btn');

  let w = 0, h = 0, running = false, score = 0, tick = 0;
  let playerX = 0.5, orbs = [], hazards = [], particles = [];

  function resize() {{
    const dpr = Math.min(window.devicePixelRatio || 1, 1 + NORM);
    w = window.innerWidth; h = window.innerHeight;
    canvas.width = w * dpr; canvas.height = h * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }}
  window.addEventListener('resize', resize);
  resize();

  function setTarget(clientX) {{
    playerX = Math.max(0.08, Math.min(0.92, clientX / Math.max(1, w)));
  }}
  canvas.addEventListener('pointerdown', (e) => setTarget(e.clientX));
  canvas.addEventListener('pointermove', (e) => {{ if (e.buttons || e.pointerType === 'touch') setTarget(e.clientX); }});

  function spawnBurst(x, y, color) {{
    const count = Math.floor(6 + NORM * 14);
    for (let i = 0; i < count; i++) {{
      const a = Math.random() * Math.PI * 2;
      const sp = 1.5 + Math.random() * 4;
      particles.push({{ x, y, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp, life: 1, color }});
    }}
  }}

  function startGame() {{
    score = 0; orbs = []; hazards = []; particles = []; running = true;
    scorePill.textContent = 'Score: 0';
    overlay.style.display = 'none';
  }}
  playBtn.addEventListener('click', startGame);

  function loop() {{
    tick += 0.02;
    const sky = ctx.createLinearGradient(0, 0, 0, h);
    if (REALISM <= 25) {{ sky.addColorStop(0, '#0f172a'); sky.addColorStop(1, '#1e293b'); }}
    else if (REALISM <= 60) {{ sky.addColorStop(0, '#091024'); sky.addColorStop(0.6, '#134e4a'); sky.addColorStop(1, '#090d16'); }}
    else {{ sky.addColorStop(0, '#050816'); sky.addColorStop(0.5, '#1e3a5f'); sky.addColorStop(0.85, '#7c2d12'); sky.addColorStop(1, '#090d16'); }}
    ctx.fillStyle = sky; ctx.fillRect(0, 0, w, h);

    ctx.strokeStyle = REALISM > 65 ? 'rgba(251,191,36,0.22)' : 'rgba(16,185,129,0.22)';
    const horizon = h * 0.55;
    for (let i = -8; i <= 8; i++) {{
      ctx.beginPath(); ctx.moveTo(w/2 + i*10, horizon); ctx.lineTo(w/2 + i*70, h); ctx.stroke();
    }}
    const off = (tick * 45) % 24;
    for (let y = 0; y < h - horizon; y += 24) {{
      const yy = horizon + y + off * (y / (h - horizon) + 0.25) % 24;
      if (yy <= h) {{ ctx.beginPath(); ctx.moveTo(0, yy); ctx.lineTo(w, yy); ctx.stroke(); }}
    }}

    if (running) {{
      if (Math.random() < 0.04) orbs.push({{ x: Math.random() * 0.84 + 0.08, y: -20, vy: 3 + Math.random() * 2.5 }});
      if (Math.random() < 0.028) hazards.push({{ x: Math.random() * 0.84 + 0.08, y: -20, vy: 3.5 + Math.random() * 3 }});
    }}

    const px = playerX * w, py = h * 0.82;
    for (let i = orbs.length - 1; i >= 0; i--) {{
      const o = orbs[i]; o.y += o.vy;
      const ox = o.x * w;
      if (NORM > 0.3) {{
        const g = ctx.createRadialGradient(ox, o.y, 2, ox, o.y, 22);
        g.addColorStop(0, 'rgba(56,189,248,0.85)'); g.addColorStop(1, 'rgba(56,189,248,0)');
        ctx.fillStyle = g; ctx.beginPath(); ctx.arc(ox, o.y, 22, 0, Math.PI*2); ctx.fill();
      }}
      ctx.fillStyle = '#38bdf8'; ctx.beginPath(); ctx.arc(ox, o.y, 10, 0, Math.PI*2); ctx.fill();
      if (Math.hypot(ox - px, o.y - py) < 28) {{
        score += 10; scorePill.textContent = 'Score: ' + score;
        spawnBurst(ox, o.y, '#38bdf8'); orbs.splice(i, 1);
      }} else if (o.y > h + 30) orbs.splice(i, 1);
    }}

    for (let i = hazards.length - 1; i >= 0; i--) {{
      const z = hazards[i]; z.y += z.vy;
      const zx = z.x * w;
      ctx.fillStyle = '#f43f5e';
      ctx.fillRect(zx - 13, z.y - 13, 26, 26);
      if (running && Math.hypot(zx - px, z.y - py) < 28) {{
        running = false;
        spawnBurst(px, py, '#f43f5e');
        overlay.querySelector('h1').textContent = 'Game Over';
        overlay.querySelector('p').textContent = 'Final Score: ' + score + ' • ' + '{safe_name}';
        playBtn.textContent = 'PLAY AGAIN';
        overlay.style.display = 'flex';
      }} else if (z.y > h + 30) hazards.splice(i, 1);
    }}

    for (let i = particles.length - 1; i >= 0; i--) {{
      const pt = particles[i]; pt.x += pt.vx; pt.y += pt.vy; pt.life -= 0.035;
      if (pt.life <= 0) {{ particles.splice(i, 1); continue; }}
      ctx.globalAlpha = pt.life; ctx.fillStyle = pt.color;
      ctx.beginPath(); ctx.arc(pt.x, pt.y, 3, 0, Math.PI*2); ctx.fill();
      ctx.globalAlpha = 1;
    }}

    ctx.save(); ctx.translate(px, py);
    ctx.beginPath(); ctx.moveTo(0, -24); ctx.lineTo(18, 0); ctx.lineTo(0, 18); ctx.lineTo(-18, 0); ctx.closePath();
    ctx.fillStyle = REALISM > 65 ? '#fbbf24' : '#10b981'; ctx.fill();
    ctx.strokeStyle = '#f8fafc'; ctx.lineWidth = 2; ctx.stroke();
    ctx.restore();

    requestAnimationFrame(loop);
  }}
  loop();
}})();
</script>
</body>
</html>
"""


def run_cmd(cmd, cwd=None):
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(map(str, cmd))}): {res.stderr or res.stdout}")
    return res


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "android_sdk": ANDROID_JAR.exists(),
        "build_tools": BUILD_TOOLS_DIR.exists(),
    })


@app.route("/", methods=["GET"])
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/build", methods=["POST"])
def build_apk():
    data = request.get_json(silent=True) or {}
    app_name = str(data.get("appName", "")).strip()[:40]
    app_version = sanitize_version(str(data.get("appVersion", "1.0.0")))
    try:
        realism = max(1, min(90, int(data.get("realism", 45))))
    except (TypeError, ValueError):
        realism = 45

    if not app_name:
        return jsonify({"error": "กรุณากรอก App name"}), 400

    pkg_suffix = sanitize_pkg_segment(app_name)
    package_name = f"com.wqy.{pkg_suffix}"
    version_code = compute_version_code(app_version)
    apk_filename = f"{sanitize_file_slug(app_name)}-v{app_version}-r{realism}.apk"

    if not ANDROID_JAR.exists() or not BUILD_TOOLS_DIR.exists():
        return jsonify({"error": "Android SDK ยังไม่พร้อมบนเซิร์ฟเวอร์ กรุณา deploy ด้วย Dockerfile บน Render.com"}), 500

    tmp_dir = Path(tempfile.mkdtemp(prefix="wqy_apk_"))

    @after_this_request
    def cleanup(response):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return response

    try:
        res_dir = tmp_dir / "res"
        (res_dir / "values").mkdir(parents=True)
        (res_dir / "drawable").mkdir(parents=True)
        assets_dir = tmp_dir / "assets"
        assets_dir.mkdir(parents=True)
        src_dir = tmp_dir / "src" / "com" / "wqy" / pkg_suffix
        src_dir.mkdir(parents=True)
        obj_dir = tmp_dir / "obj"
        obj_dir.mkdir(parents=True)
        dex_dir = tmp_dir / "dex"
        dex_dir.mkdir(parents=True)

        (res_dir / "values" / "strings.xml").write_text(
            f'<?xml version="1.0" encoding="utf-8"?>\n'
            f'<resources>\n'
            f'    <string name="app_name">{saxutils.escape(app_name)}</string>\n'
            f'</resources>\n',
            encoding="utf-8",
        )
        (res_dir / "drawable" / "ic_launcher.png").write_bytes(make_png_icon(192, realism))
        (assets_dir / "game.html").write_text(build_game_html(app_name, app_version, realism), encoding="utf-8")

        (tmp_dir / "AndroidManifest.xml").write_text(
            f'<?xml version="1.0" encoding="utf-8"?>\n'
            f'<manifest xmlns:android="http://schemas.android.com/apk/res/android"\n'
            f'    package="{package_name}"\n'
            f'    android:versionCode="{version_code}"\n'
            f'    android:versionName="{saxutils.escape(app_version)}">\n'
            f'    <uses-sdk android:minSdkVersion="24" android:targetSdkVersion="34" />\n'
            f'    <application\n'
            f'        android:label="@string/app_name"\n'
            f'        android:icon="@drawable/ic_launcher"\n'
            f'        android:hardwareAccelerated="true"\n'
            f'        android:theme="@android:style/Theme.NoTitleBar.Fullscreen">\n'
            f'        <activity\n'
            f'            android:name=".MainActivity"\n'
            f'            android:exported="true"\n'
            f'            android:screenOrientation="portrait"\n'
            f'            android:configChanges="orientation|screenSize|keyboardHidden">\n'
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
        webView.loadUrl("file:///android_asset/game.html");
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
        final_apk = tmp_dir / apk_filename

        run_cmd([aapt2, "compile", "--dir", str(res_dir), "-o", str(compiled_res)])
        run_cmd([
            aapt2, "link",
            "-o", str(unsigned_apk),
            "-I", str(ANDROID_JAR),
            "--manifest", str(tmp_dir / "AndroidManifest.xml"),
            "-A", str(assets_dir),
            "--java", str(tmp_dir / "src"),
            str(compiled_res),
        ])

        java_files = [str(p) for p in (tmp_dir / "src").rglob("*.java")]
        run_cmd([
            "javac",
            "--release", "11",
            "-cp", str(ANDROID_JAR),
            "-d", str(obj_dir),
            *java_files,
        ])

        class_files = [str(p) for p in obj_dir.rglob("*.class")]
        run_cmd([
            d8,
            "--lib", str(ANDROID_JAR),
            "--output", str(dex_dir),
            *class_files,
        ])

        with zipfile.ZipFile(unsigned_apk, "a", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(dex_dir / "classes.dex", "classes.dex")

        run_cmd([zipalign, "-f", "4", str(unsigned_apk), str(aligned_apk)])
        run_cmd([
            apksigner, "sign",
            "--ks", KEYSTORE_PATH,
            "--ks-pass", f"pass:{KEYSTORE_PASS}",
            "--key-pass", f"pass:{KEYSTORE_PASS}",
            "--ks-key-alias", KEY_ALIAS,
            "--out", str(final_apk),
            str(aligned_apk),
        ])

        return send_file(
            final_apk,
            as_attachment=True,
            download_name=apk_filename,
            mimetype="application/vnd.android.package-archive",
        )
    except Exception as exc:
        return jsonify({"error": f"Build failed: {exc}"}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
