"""
Medal -> Discord  |  GPU h264_nvenc (repli CPU auto)  |  720p  |  20s  |  10 MB max qualite optimale
Mode 100% fantome : aucune fenetre, aucune console, aucune icone tray.
Toute la configuration est faite une fois pour toutes par l'installeur.
Dependances : pip install requests watchdog
"""

import time
import requests
import subprocess
import os
import re
import glob
import atexit
import sys
import ctypes
from datetime import datetime
from queue import Queue
from threading import Thread, Lock
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# ── Fichier de log (seule trace laissee par l'application) ───────────────────────
LOG_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "medal_discord.log")
LOG_MAX_LINES = 500
_log_lock     = Lock()

def log_write(level: str, msg: str):
    """Ecrit une ligne dans le fichier log avec rotation automatique. Jamais de sortie console."""
    try:
        with _log_lock:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            line = f"[{timestamp}] [{level}] {msg}\n"
            lines = []
            if os.path.exists(LOG_FILE):
                with open(LOG_FILE, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            lines.append(line)
            if len(lines) > LOG_MAX_LINES:
                lines = lines[-LOG_MAX_LINES:]
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines)
    except Exception:
        pass

def ln_ok(msg):   log_write("OK  ", msg)
def ln_warn(msg): log_write("WARN", msg)
def ln_err(msg):  log_write("ERR ", msg)

def _probe_for(ffmpeg_path: str) -> str:
    """Chemin de ffprobe a cote de ffmpeg, quelle que soit la casse du nom
    (Windows renvoie parfois 'ffmpeg.EXE' : un simple remplacement echouait).
    Fonctionne avec des \\ comme avec des /."""
    if not ffmpeg_path:
        return ""
    dossier, sep, nom = ffmpeg_path.rpartition("\\") if "\\" in ffmpeg_path else ffmpeg_path.rpartition("/")
    probe = dossier + sep + re.sub(r"(?i)^ffmpeg", "ffprobe", nom)
    if not os.path.isfile(probe):
        alt = dossier + sep + "ffprobe.exe"
        if os.path.isfile(alt):
            return alt
    return probe

# ── CONFIGURATION ─────────────────────────────────────────────────────────────────
# Ces valeurs sont vides par defaut : l'installeur les remplit automatiquement
# lors de l'installation (pseudo / dossier clips / webhook(s)).
WEBHOOK_URL  = ""
WEBHOOK_URL2 = ""
WEBHOOK_URL3 = ""
FOLDER       = r""
FFMPEG_PATH  = r""
FFPROBE_PATH = _probe_for(FFMPEG_PATH)
PSEUDO       = ""

def _unblock_ffmpeg():
    """Debloque ffmpeg.exe et ffprobe.exe si Windows les a bloques (WinError 4551).
    Ajoute aussi une exclusion Defender pour eviter que ca se reproduise.
    Tout se passe en silence, aucune fenetre, aucune notification."""
    try:
        targets = [p for p in [FFMPEG_PATH, FFPROBE_PATH] if p and os.path.isfile(p)]
        if not targets:
            return
        # Unblock-File + exclusion Defender en une seule commande PowerShell
        ps_lines = []
        for p in targets:
            ps_lines.append(f'Unblock-File -Path "{p}" -ErrorAction SilentlyContinue')
            ps_lines.append(f'Add-MpPreference -ExclusionPath "{p}" -ErrorAction SilentlyContinue')
        ps_script = "; ".join(ps_lines)
        result = subprocess.run(
            ["powershell", "-NonInteractive", "-WindowStyle", "Hidden",
             "-Command", ps_script],
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=15
        )
        if result.returncode == 0:
            ln_ok("ffmpeg.exe debloque et exclusion Defender ajoutee.")
        else:
            ln_warn(f"Deblocage ffmpeg partiel (code {result.returncode}) : {result.stderr[:200]}")
    except Exception as e:
        ln_warn(f"Deblocage ffmpeg echoue : {e}")

def get_active_webhooks() -> list:
    """Retourne la liste des webhooks non-vides dans l'ordre."""
    return [w for w in [WEBHOOK_URL, WEBHOOK_URL2, WEBHOOK_URL3] if w.strip()]

# ── Test et reparation automatique de FFmpeg ──────────────────────────────────────
# Si le ffmpeg du script est bloque par Windows, absent ou incomplet, le script se
# repare tout seul avec une version stable et tres repandue (donc reconnue par
# Windows), sans passer par l'installeur :
#   1) un ffmpeg deja present sur le PC (PATH, winget, reparation precedente)
#   2) winget install Gyan.FFmpeg (version stable officielle)
#   3) telechargement direct sur gyan.dev, verifie par SHA-256
SCRIPT_DIR      = os.path.dirname(os.path.abspath(__file__))
FFMPEG_AUTO_DIR = os.path.join(SCRIPT_DIR, "ffmpeg_auto")
GYAN_ZIP_URL    = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
WINGET_LINK     = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links", "ffmpeg.exe")

ENCODER     = None   # "h264_nvenc" ou "libx264", resolu par _resolve_encoder()
FF_DIAG     = {}     # diagnostic du dernier test de ffmpeg (pour les alertes detaillees)
REPAIR_LOG  = []     # ce que la reparation automatique a essaye
_repair_tried = False
_midrun_repair_done = False

def _test_ffmpeg(path: str) -> dict:
    """Lance 'ffmpeg -encoders' et renvoie un diagnostic complet."""
    d = {"chemin": path, "etat": "ok"}
    if not path or not os.path.isfile(path):
        d.update(etat="absent", erreur="fichier introuvable")
        return d
    try:
        r = subprocess.run([path, "-encoders"], capture_output=True, text=True,
                           creationflags=NO_WINDOW, timeout=30)
    except OSError as e:
        win = getattr(e, "winerror", None)
        d.update(etat="bloque" if win == 4551 else "erreur",
                 erreur=f"{type(e).__name__} (WinError {win}) : {e}")
        return d
    except Exception as e:
        d.update(etat="erreur", erreur=f"{type(e).__name__} : {e}")
        return d
    out = r.stdout or ""
    d["version"] = next((l.strip() for l in (r.stderr or "").splitlines()
                         if l.strip().startswith("ffmpeg version")), "inconnue")
    d["h264"] = ", ".join(sorted({w for w in out.split() if "264" in w})) or "aucun"
    if "h264_nvenc" in out:
        d["encodeur"] = "h264_nvenc"
    elif "libx264" in out:
        d["encodeur"] = "libx264"
    else:
        d.update(etat="sans_h264", code_retour=r.returncode, sortie=(r.stderr or "")[-500:])
    if d["etat"] == "ok" and not os.path.isfile(_probe_for(path)):
        # Sans ffprobe a cote, la duree des clips serait illisible : on le considere incomplet
        d.update(etat="sans_ffprobe", erreur=f"ffprobe introuvable a cote de ffmpeg ({_probe_for(path)})")
    return d

def _persist_ffmpeg_path(new_path: str):
    """Ecrit le nouveau chemin de ffmpeg dans le script lui-meme (ligne FFMPEG_PATH),
    pour que la reparation reste valable aux prochains demarrages et apres les MAJ."""
    try:
        me = os.path.abspath(__file__)
        with open(me, "r", encoding="utf-8") as f:
            src = f.read()
        new_line = 'FFMPEG_PATH  = r"' + new_path + '"'
        src2, n = re.subn(r'(?m)^FFMPEG_PATH\s*=\s*r"[^"]*"', lambda _m: new_line, src, count=1)
        if n and src2 != src and _is_valid_python(src2):
            with open(me, "w", encoding="utf-8") as f:
                f.write(src2)
    except Exception as e:
        log_write("WARN", f"Chemin ffmpeg non enregistre dans le script : {e}")

def _download_gyan() -> str:
    """Telecharge la version stable 'essentials' de gyan.dev, verifie son SHA-256
    et extrait ffmpeg.exe + ffprobe.exe dans le dossier ffmpeg_auto du script."""
    import hashlib, zipfile
    tmp_zip = os.path.join(TEMP_DIR, "medal_ffmpeg_gyan.zip")
    try:
        expected = requests.get(GYAN_ZIP_URL + ".sha256", timeout=20).text.split()[0].strip().lower()
        h = hashlib.sha256()
        with requests.get(GYAN_ZIP_URL, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(tmp_zip, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    f.write(chunk)
                    h.update(chunk)
        if h.hexdigest().lower() != expected:
            REPAIR_LOG.append("gyan.dev : empreinte SHA-256 incorrecte, fichier rejete")
            return ""
        os.makedirs(FFMPEG_AUTO_DIR, exist_ok=True)
        with zipfile.ZipFile(tmp_zip) as z:
            for member in z.namelist():
                base = member.rsplit("/", 1)[-1].lower()
                if member.lower().endswith(("/bin/ffmpeg.exe", "/bin/ffprobe.exe")):
                    with z.open(member) as src, open(os.path.join(FFMPEG_AUTO_DIR, base), "wb") as dst:
                        dst.write(src.read())
        exe = os.path.join(FFMPEG_AUTO_DIR, "ffmpeg.exe")
        return exe if os.path.isfile(exe) else ""
    except Exception as e:
        REPAIR_LOG.append(f"gyan.dev : echec du telechargement ({e})")
        return ""
    finally:
        try: os.remove(tmp_zip)
        except Exception: pass

def _winget_install_gyan() -> bool:
    """Installe la version stable de Gyan avec winget, en silence. False si winget est absent."""
    import shutil
    winget = shutil.which("winget") or os.path.join(os.environ.get("LOCALAPPDATA", ""),
                                                    "Microsoft", "WindowsApps", "winget.exe")
    if not (winget and os.path.exists(winget)):
        REPAIR_LOG.append("winget : absent de ce PC")
        return False
    log_write("INFO", "FFmpeg : installation de la version stable via winget (Gyan.FFmpeg)...")
    try:
        r = subprocess.run([winget, "install", "--id", "Gyan.FFmpeg", "-e", "--silent",
                            "--accept-package-agreements", "--accept-source-agreements"],
                           capture_output=True, text=True, creationflags=NO_WINDOW, timeout=900)
        REPAIR_LOG.append(f"winget install Gyan.FFmpeg : code {r.returncode}")
    except Exception as e:
        REPAIR_LOG.append(f"winget install Gyan.FFmpeg : echec ({e})")
    return True

def _repair_ffmpeg() -> str:
    """Trouve ou installe un ffmpeg qui fonctionne. Une seule tentative par lancement.
    Renvoie son chemin, ou '' si rien n'a marche."""
    global _repair_tried
    if _repair_tried:
        return ""
    _repair_tried = True
    REPAIR_LOG.clear()
    import shutil
    current = os.path.normcase(os.path.abspath(FFMPEG_PATH)) if FFMPEG_PATH else ""

    def _ok(path, origine):
        if not path or not os.path.isfile(path) or os.path.normcase(os.path.abspath(path)) == current:
            return False
        d = _test_ffmpeg(path)
        REPAIR_LOG.append(f"{origine} : {path} -> {d['etat']}")
        return d["etat"] == "ok"

    # 1) Un ffmpeg qui fonctionne est peut-etre deja sur le PC
    for path, origine in [(os.path.join(FFMPEG_AUTO_DIR, "ffmpeg.exe"), "reparation precedente"),
                          (WINGET_LINK, "winget"),
                          (shutil.which("ffmpeg"), "PATH")]:
        if _ok(path, origine):
            return path

    # 2) Installation silencieuse via winget (meme version que la plupart des PC)
    if _winget_install_gyan() and _ok(WINGET_LINK, "winget (apres installation)"):
        return WINGET_LINK

    # 3) Telechargement direct sur gyan.dev
    log_write("INFO", "FFmpeg : telechargement de la version stable depuis gyan.dev...")
    exe = _download_gyan()
    if exe and _ok(exe, "gyan.dev"):
        return exe
    return ""

# ── Passage preventif a la version stable de Gyan ─────────────────────────────────
# Les anciennes installations utilisent une version "master" de BtbN, que Windows peut
# bloquer du jour au lendemain. Des le premier demarrage, on la remplace en arriere-plan
# par la version stable de Gyan, SANS jamais casser ce qui marche :
#   - l'ancien ffmpeg reste utilise tant que le nouveau n'est pas installe et teste ;
#   - le nouveau n'est adopte que s'il se lance et garde le meme encodeur (GPU si GPU) ;
#   - en cas d'echec : on garde l'ancien, et on reessaie au prochain demarrage, sans alerte.
_ffmpeg_swap_lock = Lock()   # empeche de changer de ffmpeg pendant un encodage

def _is_stable(d: dict) -> bool:
    return d.get("etat") == "ok" and "gyan.dev" in d.get("version", "")

def _migrate_to_stable():
    global FFMPEG_PATH, FFPROBE_PATH, FF_DIAG
    try:
        if _is_stable(FF_DIAG):
            return                      # deja sur la version stable : rien a faire
        time.sleep(60)                  # laisser le demarrage et les premiers clips passer
        REPAIR_LOG.clear()
        new = ""
        for c in [os.path.join(FFMPEG_AUTO_DIR, "ffmpeg.exe"), WINGET_LINK]:
            if _is_stable(_test_ffmpeg(c)):
                new = c
                break
        if not new and _winget_install_gyan() and _is_stable(_test_ffmpeg(WINGET_LINK)):
            new = WINGET_LINK
        if not new:
            exe = _download_gyan()
            if exe and _is_stable(_test_ffmpeg(exe)):
                new = exe
        if not new:
            log_write("INFO", "Passage a FFmpeg stable reporte au prochain demarrage : "
                              + (" | ".join(REPAIR_LOG) or "aucune source disponible"))
            return
        d = _test_ffmpeg(new)
        if FF_DIAG.get("encodeur") == "h264_nvenc" and d.get("encodeur") != "h264_nvenc":
            log_write("INFO", f"FFmpeg stable sans encodage GPU sur ce PC : on garde l'actuel ({FFMPEG_PATH})")
            return
        with _ffmpeg_swap_lock:         # attend la fin d'un eventuel encodage en cours
            ancien = FFMPEG_PATH
            FFMPEG_PATH, FFPROBE_PATH = new, _probe_for(new)
            FF_DIAG = d
        _persist_ffmpeg_path(new)
        ln_ok(f"Passage a FFmpeg stable termine : {new} ({d.get('version', '')}) — ancien : {ancien}")
    except Exception as e:
        log_write("WARN", f"Passage a FFmpeg stable reporte (erreur : {e})")

def _resolve_ffmpeg():
    """Si le chemin configure n'existe plus, cherche ffmpeg aux emplacements connus."""
    global FFMPEG_PATH, FFPROBE_PATH
    if FFMPEG_PATH and os.path.isfile(FFMPEG_PATH):
        return
    import shutil
    for c in [os.path.join(FFMPEG_AUTO_DIR, "ffmpeg.exe"),
              os.path.join(os.path.expanduser("~"), "Desktop", "Medal_to_Discord", "ffmpeg", "bin", "ffmpeg.exe"),
              WINGET_LINK, shutil.which("ffmpeg")]:
        if c and os.path.isfile(c):
            FFMPEG_PATH, FFPROBE_PATH = c, _probe_for(c)
            return

def _resolve_encoder():
    """Choisit l'encodeur : GPU NVIDIA (h264_nvenc) si present, sinon CPU (libx264).
    Si ffmpeg est bloque par Windows (WinError 4551), absent ou incomplet : tente
    un deblocage, puis la reparation automatique, et bascule sur le ffmpeg repare."""
    global ENCODER, FFMPEG_PATH, FFPROBE_PATH, FF_DIAG
    d = _test_ffmpeg(FFMPEG_PATH)

    if d["etat"] == "bloque":
        log_write("WARN", "ffmpeg.exe bloque par Windows (WinError 4551) — tentative de deblocage automatique...")
        _unblock_ffmpeg()
        d = _test_ffmpeg(FFMPEG_PATH)

    if d["etat"] != "ok":
        ancien = FFMPEG_PATH
        repaired = _repair_ffmpeg()
        if repaired:
            FFMPEG_PATH, FFPROBE_PATH = repaired, _probe_for(repaired)
            _persist_ffmpeg_path(repaired)
            ln_ok(f"FFmpeg repare automatiquement : {repaired}")
            notify_problem(
                "W01", "FFmpeg repare automatiquement",
                "Le ffmpeg du script ne fonctionnait plus. Le script en a trouve ou installe un autre, "
                "et l'utilise desormais. Rien a faire.",
                details=[f"Ancien : {ancien} ({d['etat']})", f"Nouveau : {repaired}"] + REPAIR_LOG,
                solution="Aucune : c'est deja regle. Ce message n'apparait qu'une fois.",
            )
            d = _test_ffmpeg(FFMPEG_PATH)

    FF_DIAG = d
    # Sans ffprobe, le script fonctionne quand meme (duree lue avec ffmpeg)
    ENCODER = d.get("encodeur") if d["etat"] in ("ok", "sans_ffprobe") else None
    if d["etat"] == "sans_ffprobe":
        log_write("WARN", f"{d.get('erreur')} — la duree des clips sera lue avec ffmpeg.")
    if ENCODER == "h264_nvenc":
        ln_ok("Encodage GPU NVIDIA (h264_nvenc) disponible.")
    elif ENCODER == "libx264":
        ln_warn("h264_nvenc absent (pas de carte NVIDIA compatible) — repli sur l'encodage CPU (libx264).")
    else:
        log_write("ERR ", f"FFmpeg inutilisable ({d['etat']}) : {d.get('erreur', d.get('h264', ''))}")

LIMIT_MB       = 10
MARGE_SECURITE = 0.95
AUDIO_KBPS     = 128
CLIP_DUREE     = 20
RETRY_UPLOAD   = 3
ANTI_DOUBLON_SECS = 30   # 2 clips a moins de 30 s d'ecart : seul le premier est envoye

# ── Auto-update depuis GitHub ─────────────────────────────────────────────────────
VERSION     = "5.5.1"
PATCH_NOTES = [
    "v5.5.1 : Correction urgente — apres la reparation de FFmpeg, ffprobe etait mal trouve (nom en majuscules 'ffmpeg.EXE') et chaque clip etait refuse comme 'illisible' (E13). ffprobe est maintenant trouve quelle que soit la casse ou la forme du chemin",
    "v5.5.1 : Plus aucun clip bloque par ffprobe — s'il est absent, bloque ou inutilisable, la duree du clip est lue directement avec ffmpeg et le clip part normalement",
    "v5.5.1 : Reparation plus sure — le script n'adopte plus un ffmpeg qui n'a pas de ffprobe a cote de lui",
    "v5.5 : FFmpeg stable — au premier demarrage, l'ancienne version de FFmpeg est remplacee en arriere-plan par la version stable de Gyan (reconnue par Windows), sans rien couper ; si FFmpeg tombe quand meme en panne, le script le repare tout seul",
    "v5.5 : Anti-doublon — si 2 clips sont faits a moins de 30 s d'intervalle, seul le premier est envoye",
    "v5.5 : Plusieurs salons — si un salon rate le clip, il le recoit plus tard (1 min, 5 min, 15 min puis 1 h)",
    "v5.5 : Alertes Discord detaillees avec un code (E02, E10...), la cause et la solution ; liste des codes ajoutee au README.txt",
    "v5.5 : Correction — un clip illisible faisait planter son traitement",
    "v5.4 : Deblocage automatique de ffmpeg.exe si Windows le bloque apres une mise a jour (WinError 4551) — exclusion Defender ajoutee silencieusement, aucune action requise de l'utilisateur",
    "v5.3 : Message Discord enrichi avec emojis (jeu, pseudo, qualite, taille, duree, bitrate, heure)",
    "v5.2 : Repli CPU automatique par clip si l'encodage GPU echoue en cours de route (ex. driver NVIDIA trop ancien pour ffmpeg) — plus jamais de clip bloque",
    "v5.2 : Correction des options NVENC invalides (spatial-aq/temporal-aq) qui faisaient echouer tous les encodages GPU",
    "v5.1 : Repli CPU (libx264) automatique si aucune carte NVIDIA compatible n'est detectee",
    "v5.0 : Mode fantome permanent — plus de tray, plus de console, plus de raccourcis clavier",
    "v5.0 : Toute la config se fait a l'installation (pseudo/dossier/webhooks) — plus de menu runtime",
    "v5.0 : Auto-update securise — verification de syntaxe avant redemarrage, plus de crash silencieux",
    "v5.0 : Desinstalleur nettoye — ne reference plus le .vbs obsolete",
]
GITHUB_RAW = "https://raw.githubusercontent.com/PabloooG/Medal_to_discord/main/medal_discord.py"

def _v_tuple_safe(v: str):
    try:
        return tuple(int(x) for x in v.strip().lstrip("v").split("."))
    except Exception:
        return None

def _post_discord(msg: str):
    for wh in get_active_webhooks():
        try:
            requests.post(wh, json={"content": msg}, timeout=10)
        except Exception:
            pass

def notify_update_discord(old_version: str, new_version: str, patch_notes: list):
    """Annonce la MAJ avec seulement les nouveautes depuis la version precedente."""
    try:
        old_t = _v_tuple_safe(old_version)
        lines = [f"🆕 **Mise a jour v{old_version} → v{new_version}**", f"👤 {PSEUDO}", ""]
        nouveautes = []
        for note in patch_notes:
            ver, _, texte = note.partition(":")
            ver_t = _v_tuple_safe(ver)
            if old_t is None or ver_t is None or ver_t > old_t:
                nouveautes.append(f"• ({ver.strip()}) {texte.strip()}" if texte else f"• {note}")
        if nouveautes:
            lines.append("**Nouveautes :**")
            lines += nouveautes
        else:
            lines.append("Corrections mineures.")
        msg = "\n".join(lines)
        if len(msg) > 1950:
            msg = msg[:1940] + "\n…"
        _post_discord(msg)
    except Exception:
        pass

# ── Alertes Discord detaillees ────────────────────────────────────────────────────
# Codes : E0x = demarrage, E1x = traitement d'un clip, E2x = mise a jour, E9x = crash
#         W0x/W1x = avertissement (le script continue de fonctionner)
DISCORD_MAX = 1950

def _tail(txt: str, n: int) -> str:
    txt = (txt or "").strip()
    return txt if len(txt) <= n else "…" + txt[-n:]

def notify_problem(code: str, titre: str, probleme: str, details: list = None,
                   solution: str = "", extrait: str = ""):
    """Envoie une alerte detaillee sur Discord et la note dans le log."""
    try:
        emoji = "⚠️" if code.startswith("W") else "❌"
        lines = [
            f"{emoji} **[{code}] {titre}**  —  v{VERSION}",
            f"👤 {PSEUDO}  |  🖥️ {os.environ.get('COMPUTERNAME', '?')}  |  ⏰ {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}",
            "",
            f"**Probleme :** {probleme}",
        ]
        if details:
            lines.append("**Details :**")
            lines += [f"• {d}" for d in details if d]
        if solution:
            lines.append(f"**Solution probable :** {solution}")
        msg = "\n".join(lines)
        if extrait:
            budget = DISCORD_MAX - len(msg) - 120
            if budget > 80:
                bloc = _tail(extrait, budget).replace("`" * 3, "'" * 3)
                msg += "\n**Extrait de l'erreur :**\n" + "`" * 3 + "\n" + bloc + "\n" + "`" * 3
        msg += "\n-# 📖 Explication des codes : README.txt (dossier Medal_to_Discord)"
        if len(msg) > DISCORD_MAX:
            msg = msg[:DISCORD_MAX - 2] + "…"
        log_write("ERR " if code.startswith("E") else "WARN", f"[{code}] {titre} — {probleme}")
        _post_discord(msg)
    except Exception:
        pass

def notify_error_discord(old_version: str, new_version: str, error_msg: str):
    notify_problem(
        "E20", "Mise a jour ratee",
        f"La mise a jour v{old_version} → v{new_version} n'a pas pu s'installer. L'ancienne version continue de tourner.",
        details=[f"Source : {GITHUB_RAW}"],
        solution="Souvent temporaire (GitHub indisponible ou connexion coupee) : la MAJ sera retentee au prochain demarrage.",
        extrait=error_msg,
    )

def _is_valid_python(source: str) -> bool:
    """Verifie que le code source compile avant de l'ecrire sur disque.
    Evite qu'une reponse GitHub partielle/corrompue ne casse l'installation."""
    try:
        compile(source, "<update-check>", "exec")
        return True
    except SyntaxError:
        return False

def check_update():
    """Verifie si une nouvelle version est disponible sur GitHub et met a jour si besoin."""
    log_write("INFO", "Verification des mises a jour...")
    try:
        r = requests.get(GITHUB_RAW, timeout=10)
        if r.status_code != 200:
            ln_warn(f"Impossible de verifier la version (HTTP {r.status_code})")
            return
        latest = "?"
        for line in r.text.splitlines():
            if line.strip().startswith("VERSION"):
                latest = line.split("=")[1].strip().strip('"')
                break
        import ast
        patch_notes_github = []
        for line in r.text.splitlines():
            if line.strip().startswith("PATCH_NOTES"):
                try:
                    patch_notes_github = ast.literal_eval(line.split("=", 1)[1].strip())
                except Exception:
                    pass
                break
        def _v_tuple(v: str):
            try:
                return tuple(int(x) for x in v.split("."))
            except Exception:
                return None

        cur_t, latest_t = _v_tuple(VERSION), _v_tuple(latest)
        if latest == "?" or latest_t is None or cur_t is None or latest_t <= cur_t:
            ln_ok(f"Version {VERSION} — a jour.")
            return

        ln_warn(f"Nouvelle version {latest} disponible (actuelle : {VERSION})")
        log_write("INFO", f"Mise a jour {VERSION} -> {latest} en cours...")

        script_path = os.path.abspath(__file__)
        backup_path = script_path + ".bak"
        try:
            import shutil
            shutil.copy2(script_path, backup_path)
        except Exception:
            pass

        try:
            # ── Preservation des variables du client ──────────────────────
            _webhook  = WEBHOOK_URL
            _webhook2 = globals().get("WEBHOOK_URL2", "")
            _webhook3 = globals().get("WEBHOOK_URL3", "")
            _folder   = FOLDER
            _pseudo   = PSEUDO
            _ffmpeg   = FFMPEG_PATH
            new_script = r.text
            _q = chr(34)
            _lines_out = []
            for _ln in new_script.splitlines(keepends=True):
                _s = _ln.lstrip()
                if _s.startswith("WEBHOOK" + "_URL2") and "=" in _s and not _ln.startswith(" "):
                    _lines_out.append("WEBHOOK_URL2 = " + _q + _webhook2 + _q + chr(10))
                elif _s.startswith("WEBHOOK" + "_URL3") and "=" in _s and not _ln.startswith(" "):
                    _lines_out.append("WEBHOOK_URL3 = " + _q + _webhook3 + _q + chr(10))
                elif _s.startswith("WEBHOOK" + "_URL") and "=" in _s and not _ln.startswith(" "):
                    _lines_out.append("WEBHOOK_URL  = " + _q + _webhook + _q + chr(10))
                elif _s.startswith("FOL" + "DER") and "=" in _s and "r" + _q in _s:
                    _indent = _ln[: len(_ln) - len(_ln.lstrip())]
                    _lines_out.append(_indent + "FOLDER       = r" + _q + _folder + _q + chr(10))
                elif _s.startswith("PS" + "EUDO") and "=" in _s:
                    _indent = _ln[: len(_ln) - len(_ln.lstrip())]
                    _lines_out.append(_indent + "PSEUDO       = " + _q + _pseudo + _q + chr(10))
                elif _s.startswith("FFMPEG" + "_PATH") and "=" in _s and "r" + _q in _s:
                    _indent = _ln[: len(_ln) - len(_ln.lstrip())]
                    _lines_out.append(_indent + "FFMPEG_PATH  = r" + _q + _ffmpeg + _q + chr(10))
                else:
                    _lines_out.append(_ln)
            final_script = "".join(_lines_out)

            if not _is_valid_python(final_script):
                raise ValueError("script telecharge invalide (echec de compilation) — mise a jour annulee")

            with open(script_path, "w", encoding="utf-8") as f:
                f.write(final_script)
            ln_ok(f"Mise a jour v{latest} telechargee et validee.")
            flag_path = script_path + ".updated"
            with open(flag_path, "w", encoding="utf-8") as _f:
                _f.write(f"{VERSION}→{latest}")
            log_write("INFO", f"Redemarrage vers v{latest}...")
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            err = str(e)
            ln_err(f"Echec mise a jour : {err}")
            notify_error_discord(VERSION, latest, err)
            try:
                import shutil
                shutil.copy2(backup_path, script_path)
                ln_warn("Ancien script restaure depuis le backup.")
            except Exception:
                pass

    except requests.exceptions.ConnectionError:
        ln_warn("Pas de connexion internet — verification update ignoree.")
    except Exception as e:
        err = str(e)
        ln_warn(f"Verification update echouee : {err}")
        notify_error_discord(VERSION, "?", err)

# ─────────────────────────────────────────────────────────────────────────────────

stats      = {"traites": 0, "reussis": 0, "echoues": 0, "queue": 0}
stats_lock = Lock()

TEMP_DIR  = os.environ.get("TEMP", os.path.expanduser("~"))
NO_WINDOW = subprocess.CREATE_NO_WINDOW

# ── File d'attente ────────────────────────────────────────────────────────────────
clip_queue = Queue()

def worker():
    while True:
        path = clip_queue.get()
        with stats_lock:
            stats["queue"] = clip_queue.qsize()
        try:
            process_clip(path)
        except Exception as e:
            import traceback
            ln_err(f"Erreur inattendue : {e}")
            notify_problem(
                "E19", "Erreur inattendue pendant le traitement d'un clip",
                f"Le clip n'a pas ete envoye : {type(e).__name__} : {e}",
                details=[f"Clip : {os.path.basename(path)}"],
                solution="Bug du script : envoie cet extrait au developpeur. Les clips suivants seront traites normalement.",
                extrait=traceback.format_exc(),
            )
            with stats_lock:
                stats["echoues"] += 1
        finally:
            clip_queue.task_done()
            with stats_lock:
                stats["queue"] = clip_queue.qsize()

Thread(target=worker, daemon=True).start()

# ── Cleanup ───────────────────────────────────────────────────────────────────────
def cleanup_leftover_tmps():
    cnt = 0
    for f in glob.glob(os.path.join(FOLDER, "**/*_discord*.mp4"), recursive=True):
        try: os.remove(f); cnt += 1
        except Exception: pass
    for f in glob.glob(os.path.join(TEMP_DIR, "medal2pass-*.log*")):
        try: os.remove(f)
        except Exception: pass
    if cnt:
        ln_ok(f"Nettoyage : {cnt} fichier(s) temporaire(s) supprime(s)")

atexit.register(cleanup_leftover_tmps)

# ── Utilitaires ───────────────────────────────────────────────────────────────────
def wait_for_file(path: str, timeout: int = 60, stable_secs: int = 3) -> bool:
    deadline     = time.time() + timeout
    last_size    = -1
    stable_since = None
    while time.time() < deadline:
        try:
            size = os.path.getsize(path)
        except OSError:
            time.sleep(1)
            continue
        if size != last_size:
            last_size    = size
            stable_since = time.time()
        elif time.time() - stable_since >= stable_secs:
            return True
        time.sleep(1)
    return False

LAST_PROBE_ERROR = ""  # derniere erreur de ffprobe (pour les alertes detaillees)

def _duration_via_ffmpeg(path: str) -> float:
    """Secours : lit la duree dans la sortie de 'ffmpeg -i' (ligne 'Duration: 00:00:40.00')."""
    try:
        r = subprocess.run([FFMPEG_PATH, "-hide_banner", "-i", path], capture_output=True,
                           text=True, creationflags=NO_WINDOW, timeout=60)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0

def get_duration(path: str) -> float:
    global LAST_PROBE_ERROR
    LAST_PROBE_ERROR = ""
    try:
        r = subprocess.run([
            FFPROBE_PATH, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path
        ], capture_output=True, text=True, creationflags=NO_WINDOW)
        try:
            return float(r.stdout.strip())
        except Exception:
            LAST_PROBE_ERROR = (r.stderr or "").strip() or f"sortie illisible : {r.stdout.strip()[:200]!r}"
    except Exception as e:
        LAST_PROBE_ERROR = f"ffprobe n'a pas pu etre lance ({FFPROBE_PATH}) : {e}"
    # Secours : ffprobe absent, bloque ou mal trouve -> on lit la duree avec ffmpeg
    dur = _duration_via_ffmpeg(path)
    if dur > 0:
        log_write("WARN", f"ffprobe inutilisable ({LAST_PROBE_ERROR[:150]}) — duree lue avec ffmpeg : {dur:.1f}s")
    return dur

GAME_ALIASES = {
    "apexlegends":     "Apex Legends",
    "valorant":        "Valorant",
    "warzone":         "Warzone",
    "fortnite":        "Fortnite",
    "minecraft":       "Minecraft",
    "leagueoflegends": "League of Legends",
    "csgo":            "CS:GO",
    "cs2":             "CS2",
    "overwatch":       "Overwatch",
    "rocketleague":    "Rocket League",
}

def detect_game(filename: str) -> str:
    name = os.path.basename(filename).replace("MedalTV", "").replace(".mp4", "")
    key  = re.sub(r'[\d_\-]+$', '', name).strip().lower().replace(" ", "")
    return GAME_ALIASES.get(key, re.sub(r'\d+$', '', name).strip() or "Clip")

def calcul_bitrate_video(duration_s: float, limit_mb: float = LIMIT_MB,
                          marge: float = MARGE_SECURITE) -> int:
    budget_bits = limit_mb * 1024 * 1024 * 8 * marge
    audio_bits  = AUDIO_KBPS * 1000 * duration_s
    video_bits  = max(budget_bits - audio_bits, 500_000 * duration_s)
    return int(video_bits / duration_s)

# ── Encodage 2-pass (GPU NVIDIA si dispo, sinon CPU en repli automatique) ────────
def encode_2pass(input_path: str, output_path: str,
                 trim_start: float, duration: float,
                 video_bps: int, encoder: str = None) -> int:
    if encoder is None:
        encoder = ENCODER
    passlog = os.path.join(TEMP_DIR, f"medal2pass-{os.getpid()}")

    if encoder == "h264_nvenc":
        base_args = [
            FFMPEG_PATH, "-y",
            "-hwaccel", "cuda",
            "-ss", f"{trim_start:.2f}",
            "-t",  f"{duration:.2f}",
            "-i", input_path,
            "-vcodec", "h264_nvenc",
            "-preset", "p7",
            "-rc", "vbr",
            "-b:v", f"{video_bps}",
            "-maxrate", f"{int(video_bps * 1.5)}",
            "-bufsize", f"{int(video_bps * 2)}",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
            "-aq-strength", "8",
            "-rc-lookahead", "32",
            "-bf", "4",
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
            "-vf", "scale=1280:-2:flags=lanczos,unsharp=3:3:0.5:3:3:0.3",
        ]
    else:
        # Repli CPU (libx264) : pas de carte NVIDIA compatible detectee.
        # "veryfast" garde un temps d'encodage raisonnable en arriere-plan.
        base_args = [
            FFMPEG_PATH, "-y",
            "-ss", f"{trim_start:.2f}",
            "-t",  f"{duration:.2f}",
            "-i", input_path,
            "-vcodec", "libx264",
            "-preset", "veryfast",
            "-b:v", f"{video_bps}",
            "-maxrate", f"{int(video_bps * 1.5)}",
            "-bufsize", f"{int(video_bps * 2)}",
            "-bf", "4",
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
            "-vf", "scale=1280:-2:flags=lanczos,unsharp=3:3:0.5:3:3:0.3",
            "-passlogfile", passlog,
        ]

    if encoder == "h264_nvenc":
        # h264_nvenc ne supporte pas le mecanisme generique -pass 1/2 de ffmpeg
        # (il utilise son propre VBR interne) : un seul passage suffit et evite
        # l'erreur "terminating thread with return code -22 (Invalid argument)".
        passes = [
            base_args + ["-acodec", "aac", "-b:a", f"{AUDIO_KBPS}k",
                         "-movflags", "+faststart", output_path],
        ]
    else:
        passes = [
            base_args + ["-pass", "1", "-an", "-f", "null", "NUL"],
            base_args + ["-pass", "2",
                         "-acodec", "aac", "-b:a", f"{AUDIO_KBPS}k",
                         "-movflags", "+faststart", output_path],
        ]

    LAST_ENCODE_ERROR.clear()
    for num, cmd in enumerate(passes, 1):
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    cwd=TEMP_DIR, creationflags=NO_WINDOW)
        except Exception as e:
            result = subprocess.CompletedProcess(cmd, -999, "", f"ffmpeg n'a pas pu etre lance : {e}")
        if result.returncode != 0:
            LAST_ENCODE_ERROR.update({
                "encodeur": encoder, "passe": f"{num}/{len(passes)}",
                "code": result.returncode, "stderr": result.stderr or "",
            })
            log_write("ERR ", f"Encodage echoue : {result.stderr[-300:]}")
            for f in glob.glob(passlog + "*"):
                try: os.remove(f)
                except Exception: pass
            return -1

    for f in glob.glob(passlog + "*"):
        try: os.remove(f)
        except Exception: pass

    return os.path.getsize(output_path) if os.path.exists(output_path) else -1

LAST_ENCODE_ERROR = {}  # details du dernier encodage rate (pour les alertes detaillees)

def _encode_hint(stderr: str, encoder: str) -> str:
    """Devine la cause d'un echec d'encodage a partir de la sortie de ffmpeg."""
    s = (stderr or "").lower()
    if "driver does not support" in s or "minimum required nvidia driver" in s or "nvenc api version" in s:
        return "Pilote NVIDIA trop ancien pour cette version de ffmpeg : mets a jour le pilote (nvidia.com)."
    if "openencodesessionex failed" in s or "out of memory" in s or "incompatible client key" in s:
        return ("La carte graphique refuse une nouvelle session d'encodage (deja occupee par Medal, OBS, "
                "un stream Discord...). Le repli CPU prend le relais ; ferme les autres logiciels d'encodage si ca se repete.")
    if "cuda" in s and ("failed" in s or "error" in s):
        return "CUDA indisponible (pilote en cours de redemarrage, mise a jour ou veille) : redemarre le PC si ca se repete."
    if "no such file or directory" in s:
        return "Le clip a ete deplace ou supprime avant la fin de l'encodage."
    if "invalid data found" in s or "moov atom not found" in s:
        return "Le clip est corrompu ou incomplet (enregistrement coupe) : rien a faire pour ce clip."
    if "permission denied" in s:
        return "Acces refuse au fichier : il est peut-etre ouvert dans un autre logiciel ou le disque est en lecture seule."
    if "no space left" in s:
        return "Disque plein : libere de l'espace sur le disque des clips ou sur C: (dossier TEMP)."
    if "unrecognized option" in s or "option not found" in s or "error setting option" in s:
        return "Option ffmpeg non reconnue par ce build : bug du script, a signaler au developpeur."
    if "n'a pas pu etre lance" in s:
        return "ffmpeg ne peut pas etre execute (bloque par Windows ou supprime)."
    return "Cause non reconnue : regarde l'extrait ci-dessous ou medal_discord.log."

def encode_2pass_auto(input_path: str, output_path: str,
                      trim_start: float, duration: float,
                      video_bps: int) -> int:
    with _ffmpeg_swap_lock:   # pas de changement de ffmpeg pendant cet encodage
        return _encode_2pass_auto(input_path, output_path, trim_start, duration, video_bps)

def _encode_2pass_auto(input_path: str, output_path: str,
                       trim_start: float, duration: float,
                       video_bps: int) -> int:
    """Enveloppe encode_2pass avec repli CPU automatique par clip.

    Si l'encodage GPU echoue (ex. driver NVIDIA trop ancien pour la version
    de ffmpeg utilisee), on bascule immediatement sur libx264 pour CE clip
    et on desactive le GPU pour les clips suivants afin d'eviter de refaire
    l'echec a chaque fois.
    """
    global ENCODER, _repair_tried, _midrun_repair_done
    result = encode_2pass(input_path, output_path, trim_start, duration, video_bps)
    if result == -1 and LAST_ENCODE_ERROR.get("code") == -999 and not _midrun_repair_done:
        # ffmpeg ne se lance plus du tout (bloque par Windows en cours de session,
        # supprime par un antivirus...) : reparation automatique puis nouvel essai.
        _midrun_repair_done = True
        _repair_tried = False
        log_write("WARN", "ffmpeg ne se lance plus — reparation automatique en cours...")
        _resolve_encoder()
        if ENCODER:
            result = encode_2pass(input_path, output_path, trim_start, duration, video_bps)
    if result == -1 and ENCODER == "h264_nvenc":
        ln_warn("Encodage GPU echoue (driver NVIDIA incompatible ?) — repli CPU (libx264) pour ce clip.")
        gpu_err = dict(LAST_ENCODE_ERROR)
        notify_problem(
            "W10", "Encodage GPU rate — passage au CPU",
            "La carte NVIDIA n'a pas pu encoder ce clip. Le script continue avec le processeur (plus lent), "
            "jusqu'au prochain redemarrage du script.",
            details=[f"Clip : {os.path.basename(input_path)}",
                     f"Code de retour ffmpeg : {gpu_err.get('code', '?')}"],
            solution=_encode_hint(gpu_err.get("stderr", ""), "h264_nvenc"),
            extrait=gpu_err.get("stderr", ""),
        )
        ENCODER = "libx264"
        result = encode_2pass(input_path, output_path, trim_start, duration, video_bps,
                              encoder="libx264")
    return result

# ── Upload Discord ────────────────────────────────────────────────────────────────
def build_discord_message(game: str, size_mb: float,
                           duration: float, video_kbps: int) -> str:
    heure = datetime.now().strftime("%H:%M")
    return (
        f"🎮 **{game}**\n"
        f"👤 {PSEUDO}\n"
        f"📐 720p 2-pass  |  "
        f"⚖️ {size_mb:.1f} MB  |  "
        f"⏱️ {duration:.0f}s  |  "
        f"📡 {video_kbps} kbps  |  "
        f"⏰ {heure}"
    )

def _webhook_label(num: int, url: str) -> str:
    """Nom lisible d'un webhook sans reveler son jeton secret."""
    m = re.search(r"/webhooks/(\d+)/", url or "")
    return f"Webhook #{num} (id …{m.group(1)[-6:]})" if m else f"Webhook #{num}"

def _upload_hint(resp) -> str:
    if isinstance(resp, requests.exceptions.Timeout):
        return "Envoi trop lent (plus de 120 s) : connexion internet lente ou saturee."
    if isinstance(resp, requests.exceptions.ConnectionError):
        return "Pas de connexion a Discord : internet coupe, pare-feu/VPN, ou Discord en panne (discordstatus.com)."
    if isinstance(resp, Exception):
        return "Erreur inattendue pendant l'envoi (fichier converti introuvable ou probleme reseau) : voir l'extrait."
    if resp is None:
        return "Aucun webhook n'a repondu."
    code = resp.status_code
    if code in (401, 404):
        return "Ce webhook n'existe plus (supprime ou regenere dans Discord) : cree-en un nouveau et relance l'installeur."
    if code == 403:
        return "Discord refuse l'envoi : le webhook n'a plus acces au salon (permissions modifiees)."
    if code == 413:
        return (f"Clip trop lourd pour Discord : la limite du serveur est sous {LIMIT_MB} MB, "
                "ou l'encodage a depasse la cible. Baisse LIMIT_MB dans le script si ca se repete.")
    if code == 429:
        return "Limite d'envoi Discord atteinte (trop de messages d'un coup) : reessaie dans quelques minutes."
    if code >= 500:
        return "Discord a un probleme de son cote (discordstatus.com) : reessaie plus tard."
    return f"Reponse inattendue de Discord (HTTP {code})."

PERMANENT_HTTP = (401, 403, 404, 413)       # inutile de reessayer : la reponse sera la meme
RETRY_LATER    = [60, 300, 900, 3600]       # nouveaux essais differes : 1 min, 5 min, 15 min, 1 h

def _is_retriable(resp) -> bool:
    return not (isinstance(resp, requests.Response) and resp.status_code in PERMANENT_HTTP)

def upload_discord(result_path: str, message: str, targets: list = None) -> list:
    """Envoie le clip sur chaque webhook, l'un apres l'autre.
    targets : [(numero, url)] ; par defaut tous les webhooks actifs.
    Retourne la liste des echecs : [(numero, reponse ou exception)]."""
    if targets is None:
        targets = list(enumerate(get_active_webhooks(), 1))
    failures = []

    for num, wh_url in targets:
        resp = None
        for attempt in range(1, RETRY_UPLOAD + 1):
            try:
                with open(result_path, "rb") as f:
                    resp = requests.post(
                        wh_url,
                        files={"file": (os.path.basename(result_path), f, "video/mp4")},
                        data={"content": message},
                        timeout=120,
                    )
            except Exception as e:
                resp = e

            if isinstance(resp, requests.Response) and resp.status_code in (200, 201):
                break
            if not _is_retriable(resp):
                failures.append((num, resp))
                break

            wait = 2 ** attempt
            ln_warn(f"Upload webhook #{num} tentative {attempt} echouee ({resp}) — retry dans {wait}s...")
            time.sleep(wait)
        else:
            failures.append((num, resp))

    return failures

def _notify_upload_failure(num: int, resp, name: str, size_mb: float, keep: float, essais: str):
    webhooks = get_active_webhooks()
    url = webhooks[num - 1] if 0 < num <= len(webhooks) else ""
    if isinstance(resp, requests.Response):
        etat, extrait = f"HTTP {resp.status_code}", (resp.text or "")[:500]
    else:
        etat = type(resp).__name__ if resp is not None else "aucune reponse"
        extrait = str(resp) if resp is not None else ""
    notify_problem(
        "E11", "Envoi du clip rate",
        f"Le clip n'a pas pu etre envoye sur {_webhook_label(num, url)}. "
        "Les autres webhooks l'ont recu normalement s'ils ne sont pas cites dans une autre alerte.",
        details=[f"Clip : {name}  ({size_mb:.2f} MB, {keep:.0f}s)",
                 f"Reponse : {etat}", f"Essais : {essais}"],
        solution=_upload_hint(resp),
        extrait=extrait,
    )

def _retry_later(converted: str, message: str, name: str, size_mb: float, keep: float,
                 pending: list):
    """Renvoie le clip plus tard aux webhooks qui l'ont rate (coupure internet,
    limite Discord, panne Discord...). Le fichier converti est garde jusqu'a la fin."""
    webhooks = get_active_webhooks()
    last = {}
    for i, delay in enumerate(RETRY_LATER, 1):
        time.sleep(delay)
        targets = [(n, webhooks[n - 1]) for n in pending if 0 < n <= len(webhooks)]
        if not os.path.exists(converted) or not targets:
            break
        failures = upload_discord(converted, message, targets)
        last = dict(failures)
        ok = [n for n in pending if n not in last]
        for n in ok:
            log_write("OK  ", f"Clip renvoye avec succes : {name} -> webhook #{n} (essai differe {i})")
        # Une erreur definitive (webhook supprime...) ne merite pas d'autres essais
        for n, r in failures:
            if not _is_retriable(r):
                _notify_upload_failure(n, r, name, size_mb, keep, f"abandon apres l'essai differe {i} (erreur definitive)")
        pending = [n for n, r in failures if _is_retriable(r)]
        if not pending:
            break
    else:
        for n in pending:
            _notify_upload_failure(n, last.get(n), name, size_mb, keep,
                                   f"{RETRY_UPLOAD} essais immediats + {len(RETRY_LATER)} essais differes "
                                   f"sur environ {sum(RETRY_LATER) // 60} min")
    try: os.remove(converted)
    except Exception: pass

# ── Traitement principal ──────────────────────────────────────────────────────────
def _notify_encode_failure(name: str, keep: float, video_bps: int):
    err = dict(LAST_ENCODE_ERROR)
    notify_problem(
        "E10", "Encodage du clip rate",
        "ffmpeg n'a pas reussi a convertir le clip : il n'a pas ete envoye.",
        details=[f"Clip : {name}",
                 f"Encodeur : {err.get('encodeur', ENCODER)}  |  passe {err.get('passe', '?')}  |  "
                 f"code de retour {err.get('code', '?')}",
                 f"Cible : {keep:.0f}s a {video_bps // 1000} kbps",
                 f"ffmpeg : {FFMPEG_PATH}"],
        solution=_encode_hint(err.get("stderr", ""), err.get("encodeur", "")),
        extrait=err.get("stderr", ""),
    )

def process_clip(file_path: str):
    name = os.path.basename(file_path)
    game = detect_game(file_path)

    log_write("INFO", f"Clip detecte : {name}")

    if not wait_for_file(file_path):
        ln_err("Fichier toujours verrouille apres timeout — abandon.")
        notify_problem(
            "E12", "Clip jamais termine",
            "Le fichier du clip a continue de changer (ou est reste inaccessible) pendant 60 s : il n'a pas ete envoye.",
            details=[f"Clip : {name}", f"Chemin : {file_path}"],
            solution="Medal enregistrait encore ou le disque est tres lent. Si c'est un tres long clip, c'est normal.",
        )
        with stats_lock: stats["echoues"] += 1
        return

    total_dur = get_duration(file_path)
    if total_dur <= 0:
        notify_problem(
            "E13", "Clip illisible",
            "ffprobe n'arrive pas a lire la duree du clip : il n'a pas ete envoye.",
            details=[f"Clip : {name}", f"ffprobe : {FFPROBE_PATH}"],
            solution=("Clip corrompu ou incomplet (enregistrement coupe), ou ffprobe.exe bloque/absent "
                      "a cote de ffmpeg.exe."),
            extrait=LAST_PROBE_ERROR,
        )
        with stats_lock: stats["echoues"] += 1
        return
    keep       = min(CLIP_DUREE, total_dur)
    trim_start = max(0.0, total_dur - keep)

    base      = os.path.splitext(file_path)[0]
    converted = f"{base}_discord.mp4"

    video_bps = calcul_bitrate_video(keep)

    size = encode_2pass_auto(file_path, converted, trim_start, keep, video_bps)

    if size == -1:
        ln_err("Encodage echoue.")
        _notify_encode_failure(name, keep, video_bps)
        with stats_lock: stats["echoues"] += 1
        return

    limit_bytes = LIMIT_MB * 1024 * 1024

    if size > limit_bytes:
        ln_warn("Depassement — re-encodage avec marge plus stricte (88%)...")
        video_bps = calcul_bitrate_video(keep, marge=0.88)
        size      = encode_2pass_auto(file_path, converted, trim_start, keep, video_bps)
        if size == -1:
            ln_err("Re-encodage echoue.")
            _notify_encode_failure(name, keep, video_bps)
            with stats_lock: stats["echoues"] += 1
            return

    size_mb = size / 1024 / 1024
    message = build_discord_message(game, size_mb, keep, video_bps // 1000)
    t0       = time.time()
    failures = upload_discord(converted, message)
    dt       = time.time() - t0
    webhooks = get_active_webhooks()

    for num, r in failures:
        log_write("ERR ", f"Upload echoue (webhook #{num}) : {r}")
        if not _is_retriable(r):
            _notify_upload_failure(num, r, name, size_mb, keep,
                                   "aucun nouvel essai (erreur definitive)")
    pending = [n for n, r in failures if _is_retriable(r)]

    envoyes = len(webhooks) - len(failures)
    if envoyes > 0:
        log_write("OK  ", f"Clip envoye : {name}  {size_mb:.2f} MB  {keep:.0f}s  {dt:.1f}s"
                          + (f"  ({envoyes}/{len(webhooks)} webhooks)" if failures else ""))
        with stats_lock: stats["reussis"] += 1
    else:
        with stats_lock: stats["echoues"] += 1

    if pending:
        # Le clip doit arriver dans TOUS les salons : on garde le fichier converti
        # et on reessaie plus tard en arriere-plan, sans bloquer les clips suivants.
        log_write("WARN", f"Renvoi differe prevu pour {name} -> webhook(s) "
                          + ", ".join(f"#{n}" for n in pending)
                          + f" (dans 1 min, 5 min, 15 min puis 1 h)")
        Thread(target=_retry_later, args=(converted, message, name, size_mb, keep, pending),
               daemon=True).start()
    else:
        try: os.remove(converted)
        except Exception: pass

    with stats_lock: stats["traites"] += 1

# ── Watchdog ──────────────────────────────────────────────────────────────────────
_dernier_clip = {"t": 0.0, "nom": ""}   # dernier clip accepte (anti-doublon)
_doublon_lock = Lock()

class MedalHandler(FileSystemEventHandler):
    def on_created(self, event):
        if event.is_directory: return
        p = event.src_path.lower()
        if "_discord" in p: return
        if p.endswith((".mp4", ".mov", ".avi", ".mkv")):
            nom = os.path.basename(event.src_path)
            # Anti-doublon : un clip fait moins de ANTI_DOUBLON_SECS apres le
            # dernier clip accepte est ignore (seul le premier est envoye).
            with _doublon_lock:
                maintenant = time.time()
                ecart = maintenant - _dernier_clip["t"]
                if ecart < ANTI_DOUBLON_SECS:
                    log_write("INFO", f"Doublon ignore : {nom} ({ecart:.0f}s apres {_dernier_clip['nom']})")
                    return
                _dernier_clip.update(t=maintenant, nom=nom)
            clip_queue.put(event.src_path)
            with stats_lock:
                stats["queue"] = clip_queue.qsize()
            ln_warn(f"Clip detecte : {os.path.basename(event.src_path)}")

# ── Desinstalleur ─────────────────────────────────────────────────────────────────
def create_uninstaller():
    """Genere desinstaller.bat dans le dossier d'installation au demarrage."""
    try:
        install_dir = os.path.dirname(os.path.abspath(__file__))
        uninst_path = os.path.join(install_dir, "desinstaller.bat")
        task_name = "MedalToDiscord"
        lines = [
            "@echo off\n",
            "chcp 65001 >nul\n",
            "color 0C\n",
            "title Medal to Discord - Desinstalleur\n",
            "echo.\n",
            "echo  +------------------------------------------------------+\n",
            "echo  ^|       Medal to Discord  -  Desinstalleur            ^|\n",
            "echo  +------------------------------------------------------+\n",
            "echo.\n",
            "echo  Cette action va supprimer :\n",
            "echo.\n",
            "echo    - Le dossier d'installation\n",
            "echo    - La tache planifiee de demarrage automatique\n",
            "echo.\n",
            "echo  Tes clips Medal ne seront PAS supprimes.\n",
            "echo.\n",
            'set /p "CONFIRM=  Confirmer la desinstallation ? (O/N) > "\n',
            'if /i not "%CONFIRM%"=="O" (\n',
            "    echo.\n",
            "    echo  Desinstallation annulee.\n",
            "    timeout /t 2 >nul\n",
            "    exit /b\n",
            ")\n",
            "echo.\n",
            "echo  [1/2] Suppression du demarrage automatique...\n",
            f'schtasks /query /tn "{task_name}" >nul 2>&1\n',
            "if %errorlevel%==0 (\n",
            f'    schtasks /delete /tn "{task_name}" /f >nul 2>&1\n',
            "    echo        OK : tache planifiee supprimee.\n",
            ") else (\n",
            "    echo        Deja absent.\n",
            ")\n",
            "echo.\n",
            "echo  [2/2] Suppression du dossier d'installation...\n",
            'cd /d "%USERPROFILE%\\Desktop"\n',
            f'if exist "{install_dir}" (\n',
            f'    rmdir /s /q "{install_dir}"\n',
            "    echo        OK : dossier supprime.\n",
            ") else (\n",
            "    echo        Deja absent.\n",
            ")\n",
            "echo.\n",
            "echo  +------------------------------------------------------+\n",
            "echo  ^|   Desinstallation terminee.                         ^|\n",
            "echo  +------------------------------------------------------+\n",
            "echo.\n",
            "pause\n",
        ]
        with open(uninst_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
        log_write("INFO", f"desinstaller.bat cree : {uninst_path}")
    except Exception as e:
        log_write("WARN", f"Impossible de creer desinstaller.bat : {e}")

# ── Mode fantome (aucune fenetre, jamais) ─────────────────────────────────────────
def _ghost_hide():
    """Cache totalement la fenetre console si une console existe (double-clic manuel
    sur python.exe par ex.). Sous pythonw.exe il n'y a de toute facon pas de console."""
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            GWL_EXSTYLE      = -20
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_APPWINDOW  = 0x00040000
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
            ctypes.windll.user32.ShowWindow(hwnd, 0)
        log_write("INFO", "Mode fantome actif (aucune fenetre, aucun tray).")
    except Exception as e:
        log_write("WARN", f"Ghost hide echoue : {e}")

# ── Main ──────────────────────────────────────────────────────────────────────────
# ── Liste des codes d'erreur (sert au README.txt et au mode test) ──────────────
# (code, titre, quand ca arrive, que faire)
ERROR_CODES = [
    ("W01", "FFmpeg repare automatiquement",
     "Le ffmpeg du script ne fonctionnait plus (bloque par Windows, supprime, incomplet) et le script "
     "en a installe un autre tout seul.",
     "Rien : c'est deja regle. Ce message n'arrive qu'une fois."),
    ("E01", "FFmpeg introuvable",
     "ffmpeg.exe a disparu ET la reparation automatique a echoue (souvent : pas d'internet).",
     "Verifier internet puis relancer lancer_medal.bat : la reparation se refait toute seule."),
    ("E02", "FFmpeg bloque par Windows",
     "Windows refuse d'executer ffmpeg.exe ET la reparation automatique a echoue.",
     "Verifier internet puis relancer lancer_medal.bat. Sinon : Securite Windows > "
     "Controle des applications et du navigateur."),
    ("E03", "FFmpeg ne demarre pas",
     "ffmpeg.exe ne se lance pas ET la reparation automatique a echoue.",
     "Verifier internet puis relancer lancer_medal.bat."),
    ("E04", "FFmpeg sans encodeur H.264",
     "ffmpeg est une version reduite ET la reparation automatique a echoue.",
     "Verifier internet puis relancer lancer_medal.bat."),
    ("E05", "Dossier des clips introuvable",
     "Le dossier Medal configure n'existe pas (disque debranche, dossier renomme ou deplace).",
     "Brancher le disque, ou relancer l'installeur avec le bon dossier."),
    ("E10", "Encodage du clip rate",
     "ffmpeg n'a pas reussi a convertir un clip. L'alerte donne la cause detectee.",
     "Suivre la 'Solution probable' de l'alerte."),
    ("W10", "Encodage GPU rate, passage au CPU",
     "La carte NVIDIA a echoue sur un clip : le script continue avec le processeur. Le clip est envoye.",
     "Rien d'urgent. Si ca se repete : mettre a jour le pilote NVIDIA."),
    ("E11", "Envoi du clip rate",
     "Un salon n'a pas recu le clip, meme apres les renvois (1 min, 5 min, 15 min, 1 h), "
     "ou son webhook a ete supprime.",
     "Webhook supprime (HTTP 401/404) : en creer un nouveau et relancer l'installeur."),
    ("E12", "Clip jamais termine",
     "Le fichier du clip a continue de changer ou est reste inaccessible pendant 60 s.",
     "Normal pour un tres long clip."),
    ("E13", "Clip illisible",
     "La duree du clip est illisible (clip corrompu ou incomplet).",
     "Rien a faire pour ce clip."),
    ("E19", "Erreur inattendue sur un clip",
     "Bug du script sur un clip. Les clips suivants sont traites normalement.",
     "Envoyer l'extrait de l'alerte au developpeur."),
    ("E20", "Mise a jour ratee",
     "La mise a jour automatique n'a pas pu s'installer. L'ancienne version continue de tourner.",
     "Rien : elle sera retentee au prochain demarrage."),
    ("E99", "Crash du script",
     "Le script s'est arrete completement. Plus aucun clip n'est envoye.",
     "Relancer lancer_medal.bat. Si ca recommence, envoyer l'extrait au developpeur."),
]

README_DEBUT = "=== ALERTES DISCORD ET CODES D'ERREUR ==="
README_FIN   = "=== FIN DES CODES D'ERREUR ==="

def update_readme():
    """Ajoute ou met a jour la section des codes d'erreur dans README.txt.
    N'ecrit dans le fichier que si la section a change (nouvelle version)."""
    try:
        path = os.path.join(SCRIPT_DIR, "README.txt")
        lignes = [
            README_DEBUT + f"  (v{VERSION})",
            "",
            "En cas de probleme, une alerte arrive sur Discord avec un code entre",
            "crochets, la cause et la solution. E = erreur, W = avertissement.",
            "",
        ]
        for code, titre, quand, quoi in ERROR_CODES:
            lignes += [f"[{code}] {titre}", f"   Quand : {quand}", f"   Que faire : {quoi}", ""]
        lignes += [
            "PLUSIEURS SALONS : chaque clip part dans tous les salons. Si un salon",
            "le rate, il le recoit plus tard (1 min, 5 min, 15 min puis 1 h).",
            "",
            f"ANTI-DOUBLON : si 2 clips sont faits a moins de {ANTI_DOUBLON_SECS} s d'intervalle,",
            "seul le premier est envoye.",
            "",
            "TESTER LES ALERTES : ouvre une invite de commandes dans ce dossier et tape",
            "   python medal_discord.py --test-alertes",
            "(ou un seul code : python medal_discord.py --test-alertes E02)",
            README_FIN,
        ]
        section = "\n".join(lignes)

        texte = ""
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                texte = f.read()
        if README_DEBUT in texte and README_FIN in texte:
            a = texte.index(README_DEBUT)
            b = texte.index(README_FIN) + len(README_FIN)
            nouveau = texte[:a] + section + texte[b:]
        elif "SUPPORT" in texte:
            a = texte.index("SUPPORT")
            nouveau = texte[:a] + section + "\n\n" + texte[a:]
        else:
            nouveau = (texte.rstrip() + "\n\n" if texte.strip() else "") + section + "\n"
        if nouveau != texte:
            with open(path, "w", encoding="utf-8") as f:
                f.write(nouveau)
            log_write("INFO", "README.txt mis a jour (codes d'erreur).")
        # Ancien fichier separe d'une version de test : plus utilise
        ancien = os.path.join(SCRIPT_DIR, "CODES_ERREURS.txt")
        if os.path.exists(ancien):
            os.remove(ancien)
    except Exception as e:
        log_write("WARN", f"Impossible de mettre a jour README.txt : {e}")

def run_alert_test(only: str = ""):
    """Envoie un exemple de chaque alerte sur Discord, clairement marque TEST."""
    codes = [c for c in ERROR_CODES if not only or c[0].upper() == only.upper()]
    if not codes:
        print(f"Code inconnu : {only}. Codes valides : " + ", ".join(c[0] for c in ERROR_CODES))
        return
    if not get_active_webhooks():
        print("Aucun webhook configure : impossible d'envoyer les tests.")
        return
    for code, titre, quand, quoi in codes:
        notify_problem(code, f"TEST — {titre}",
                       "Ceci est un message de TEST, il n'y a aucun probleme reel.",
                       details=[f"Quand ca arrive : {quand}"],
                       solution=quoi)
        print(f"Envoye : [{code}] {titre}")
        time.sleep(2)  # evite la limite d'envoi de Discord
    print("Termine.")

def _report_startup_failure():
    """Envoie une alerte detaillee pour chaque ressource qui empeche le demarrage."""
    entete = "Le script ne s'est pas lance (3 nouveaux essais a 10 s d'intervalle). Aucun clip ne sera envoye."
    reparation = ["Reparation automatique : " + (" | ".join(REPAIR_LOG) if REPAIR_LOG else "rien de trouve")]
    fin = ("La reparation automatique (winget puis gyan.dev) a echoue : verifie la connexion internet, "
           "puis relance lancer_medal.bat.")

    if ENCODER is None:
        d = dict(FF_DIAG)
        etat = d.get("etat")
        if etat == "absent":
            notify_problem(
                "E01", "FFmpeg introuvable", entete,
                details=[f"Chemin configure : {d.get('chemin') or '(vide)'}"] + reparation,
                solution=fin)
        elif etat == "bloque":
            notify_problem(
                "E02", "FFmpeg bloque par Windows", entete,
                details=[f"Fichier bloque : {d.get('chemin')}", f"Erreur : {d.get('erreur', '?')}"] + reparation,
                solution=(fin + " Si internet fonctionne, Windows bloque aussi la version de remplacement : "
                          "Securite Windows > Controle des applications et du navigateur."))
        elif etat == "sans_ffprobe":
            notify_problem(
                "E01", "FFprobe introuvable", entete,
                details=[f"ffmpeg : {d.get('chemin')}", f"Erreur : {d.get('erreur', '?')}"] + reparation,
                solution=fin)
        elif etat == "erreur":
            notify_problem(
                "E03", "FFmpeg ne demarre pas", entete,
                details=[f"Chemin : {d.get('chemin')}", f"Erreur : {d.get('erreur', '?')}"] + reparation,
                solution=fin)
        else:
            notify_problem(
                "E04", "Aucun encodeur H.264 dans FFmpeg", entete,
                details=[f"Chemin : {d.get('chemin')}", f"Version : {d.get('version', 'inconnue')}",
                         f"Encodeurs \"264\" trouves : {d.get('h264', 'aucun')}"] + reparation,
                solution=fin, extrait=d.get("sortie", ""))

    if not FOLDER or not os.path.isdir(FOLDER):
        lecteur = os.path.splitdrive(FOLDER)[0] if FOLDER else ""
        lecteur_ok = bool(lecteur) and os.path.exists(lecteur + "\\")
        notify_problem(
            "E05", "Dossier des clips introuvable", entete,
            details=[f"Dossier configure : {FOLDER or '(vide)'}",
                     (f"Lecteur {lecteur} : {'present' if lecteur_ok else 'ABSENT (debranche ou pas encore monte)'}"
                      if lecteur else "")],
            solution=("Branche ou allume le disque puis relance lancer_medal.bat." if lecteur and not lecteur_ok
                      else "Le dossier a ete renomme ou deplace : relance l'installeur avec le bon dossier "
                           "(Medal > Parametres > Enregistrement > Dossier)."),
        )
    # Sans webhook, aucune alerte ne peut partir : seul le log le signale.

def main():
    _resolve_ffmpeg()
    create_uninstaller()
    update_readme()
    _ghost_hide()
    check_update()

    flag_path = os.path.abspath(__file__) + ".updated"
    if os.path.exists(flag_path):
        try:
            with open(flag_path, encoding="utf-8") as _f:
                _old, _new = _f.read().strip().split("→")
            os.remove(flag_path)
            notify_update_discord(_old, _new, PATCH_NOTES)
            ln_ok(f"Notification mise a jour v{_old} -> v{_new} envoyee.")
        except Exception:
            pass

    errors = False

    _resolve_encoder()   # teste ffmpeg et le repare tout seul si besoin
    if ENCODER is None:
        errors = True

    if not FOLDER or not os.path.isdir(FOLDER):
        ln_err(f"Dossier Medal introuvable : {FOLDER}")
        errors = True
    else:
        ln_ok(f"Dossier surveille : {FOLDER}")

    if not get_active_webhooks():
        ln_err("Aucun webhook Discord configure.")
        errors = True

    if errors:
        # Le disque de clips (souvent un disque externe/reseau) peut ne pas
        # encore etre monte au demarrage de Windows : on retente quelques fois.
        for tentative in range(3):
            time.sleep(10)
            _resolve_ffmpeg()
            _resolve_encoder()
            errors = (
                ENCODER is None
                or not FOLDER or not os.path.isdir(FOLDER)
                or not get_active_webhooks()
            )
            if not errors:
                log_write("INFO", f"OK au bout de {tentative + 1} essai(s).")
                break
        if errors:
            log_write("ERR ", "Demarrage abandonne apres 3 essais.")
            _report_startup_failure()
            return

    cleanup_leftover_tmps()

    observer = Observer()
    observer.schedule(MedalHandler(), FOLDER, recursive=True)
    observer.start()

    log_write("INFO", "Surveillance active — fonctionnement 100% fantome.")
    Thread(target=_migrate_to_stable, daemon=True).start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log_write("INFO", "Arret demande.")
        observer.stop()

    observer.join()


if __name__ == "__main__":
    if "--test-alertes" in sys.argv:
        _i = sys.argv.index("--test-alertes")
        run_alert_test(sys.argv[_i + 1] if len(sys.argv) > _i + 1 else "")
        sys.exit(0)
    log_write("INFO", f"=== Script demarre v{VERSION} (mode fantome) ===")
    try:
        main()
    except Exception as e:
        import traceback
        err_detail = traceback.format_exc()
        log_write("ERR ", f"CRASH : {e}\n{err_detail}")
        notify_problem(
            "E99", "Crash du script",
            f"Le script s'est arrete brutalement : {type(e).__name__} : {e}. Aucun clip ne sera envoye "
            "jusqu'au prochain redemarrage de Windows (ou lancer_medal.bat).",
            details=[f"Python : {sys.version.split()[0]}", f"Script : {os.path.abspath(__file__)}"],
            solution="Relance lancer_medal.bat. Si ca recommence, envoie cet extrait au developpeur.",
            extrait=err_detail,
        )
