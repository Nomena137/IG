import os
import json
import time
import uuid
import random
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify
from werkzeug.utils import secure_filename
from instagrapi import Client
from apscheduler.schedulers.background import BackgroundScheduler
import pyotp
import requests

app = Flask(__name__)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'uploads')
SESSION_FOLDER = os.path.join(BASE_DIR, 'sessions')
DATA_FILE = os.path.join(BASE_DIR, 'data.json')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(SESSION_FOLDER, exist_ok=True)

scheduler = BackgroundScheduler()
scheduler.start()


def load_data():
    if not os.path.exists(DATA_FILE):
        return {
            "accounts": [],
            "posts": [],
            "logs": [
                {
                    "id": str(uuid.uuid4()),
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "account": "@system",
                    "type": "SYS",
                    "message": "InstaFlow Engine démarré — prêt pour la connexion IG & planification."
                }
            ]
        }
    with open(DATA_FILE, 'r', encoding='utf-8') as f:
        data = json.load(f)
    data.setdefault("accounts", [])
    data.setdefault("posts", [])
    data.setdefault("logs", [])
    return data


def save_data(data):
    with open(DATA_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def add_log(account_name, log_type, message):
    data = load_data()
    data["logs"].append({
        "id": str(uuid.uuid4()),
        "time": datetime.now().strftime("%H:%M:%S"),
        "account": account_name if account_name.startswith("@") else f"@{account_name}",
        "type": log_type,
        "message": message
    })
    # Garder les 200 derniers logs
    data["logs"] = data["logs"][-200:]
    save_data(data)


def resolve_2fa_code(totp_secret="", manual_code=""):
    secret = (totp_secret or "").replace(" ", "").strip()
    code = (manual_code or "").strip()
    if secret:
        return pyotp.TOTP(secret).now()
    return code


def apply_decoy_fingerprint(cl, session_path):
    """Charge la session existante ou génère une empreinte mobile persistante avec 'version_code'."""
    if os.path.exists(session_path):
        try:
            cl.load_settings(session_path)
            return
        except Exception:
            pass

    cl.uuid = str(uuid.uuid4())
    cl.phone_id = str(uuid.uuid4())
    cl.ad_id = str(uuid.uuid4())
    cl.apps_flyer_id = f"{int(time.time() * 1000)}-{random.randint(1000000, 9999999)}"
    cl.android_device_id = f"android-{uuid.uuid4().hex[:16]}"
    cl.set_locale("en_US")
    cl.set_timezone_offset(-5 * 3600)


def get_ig_client(account):
    cl = Client()
    if account.get("proxy"):
        cl.set_proxy(account["proxy"])

    session_path = os.path.join(SESSION_FOLDER, f"{account['username']}.json")
    apply_decoy_fingerprint(cl, session_path)

    code_2fa = resolve_2fa_code(
        account.get("totp_secret", ""),
        account.get("twofa_code", "")
    )

    if code_2fa:
        cl.login(account["username"], account["password"], verification_code=code_2fa)
    else:
        cl.login(account["username"], account["password"])

    cl.dump_settings(session_path)
    return cl


def execute_scheduled_post(post_id):
    data = load_data()
    post = next((p for p in data["posts"] if p["id"] == post_id), None)
    if not post or post["status"] != "En attente":
        return

    account = next((a for a in data["accounts"] if a["id"] == post["account_id"]), None)
    if not account:
        post["status"] = "Erreur : Compte introuvable"
        save_data(data)
        add_log("@system", "ERR", f"Post {post['filename']} annulé : compte introuvable.")
        return

    try:
        post["status"] = "Publication en cours..."
        save_data(data)
        add_log(account["username"], "POST", f"Préparation envoi {post['filename']}...")

        # Léger jitter anti-motif (3 à 10s)
        time.sleep(random.uniform(3, 10))

        cl = get_ig_client(account)
        media_path = post["media_path"]
        caption = post["caption"]

        if media_path.lower().endswith(('.mp4', '.mov')):
            cl.clip_upload(media_path, caption=caption)
            media_kind = "Reel"
        else:
            cl.photo_upload(media_path, caption=caption)
            media_kind = "Photo"

        post["status"] = "Publié avec succès"
        account["status"] = "Connecté"
        account["posts_sent"] = account.get("posts_sent", 0) + 1
        save_data(data)
        add_log(account["username"], "POST", f"{media_kind} '{post['filename']}' publié avec succès.")
    except Exception as e:
        post["status"] = f"Erreur : {str(e)}"
        account["status"] = "À vérifier"
        save_data(data)
        add_log(account["username"], "ERR", f"Échec publication {post['filename']} : {str(e)}")


def reload_pending_jobs():
    data = load_data()
    now = datetime.now()
    for post in data["posts"]:
        if post["status"] == "En attente":
            run_date = datetime.fromisoformat(post["scheduled_time"])
            if run_date > now:
                scheduler.add_job(
                    execute_scheduled_post,
                    'date',
                    run_date=run_date,
                    args=[post["id"]],
                    id=post["id"],
                    replace_existing=True
                )
            else:
                post["status"] = "Expiré (Serveur éteint)"
    save_data(data)


reload_pending_jobs()


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/state', methods=['GET'])
def get_state():
    data = load_data()
    safe_accounts = [
        {k: v for k, v in acc.items() if k not in ('password', 'totp_secret', 'twofa_code')}
        for acc in data["accounts"]
    ]
    return jsonify({
        "accounts": safe_accounts,
        "posts": data["posts"],
        "logs": data["logs"]
    })


@app.route('/api/test-proxy', methods=['POST'])
def test_proxy():
    req = request.json or {}
    proxy = (req.get('proxy') or '').strip()
    proxies = {"http": proxy, "https": proxy} if proxy else None

    try:
        resp = requests.get("https://api.ipify.org?format=json", proxies=proxies, timeout=10)
        resp.raise_for_status()
        ip = resp.json().get("ip")
        mode = "Proxy" if proxy else "IP Directe"
        add_log("@proxy-check", "PROXY", f"{mode} vérifié — IP sortante : {ip}")
        return jsonify({"ok": True, "ip": ip, "mode": mode})
    except Exception as e:
        add_log("@proxy-check", "ERR", f"Échec test proxy ({proxy or 'direct'}) : {str(e)}")
        return jsonify({"ok": False, "error": f"Échec test proxy : {str(e)}"}), 400


@app.route('/api/accounts', methods=['POST'])
def add_account():
    req = request.json or {}
    username = (req.get('username') or '').strip().lstrip("@")
    password = (req.get('password') or '').strip()
    proxy = (req.get('proxy') or '').strip()
    enable_2fa = bool(req.get('enable_2fa', False))
    totp_secret = (req.get('totp_secret') or '').strip()
    twofa_code = (req.get('twofa_code') or '').strip()
    detected_ip = (req.get('detected_ip') or '').strip()

    if not username or not password:
        return jsonify({"error": "Nom d'utilisateur et mot de passe requis."}), 400

    if enable_2fa and not totp_secret and not twofa_code:
        return jsonify({"error": "Renseignez une clé secrète TOTP ou un code 2FA à 6 chiffres."}), 400

    temp_acc = {
        "username": username,
        "password": password,
        "proxy": proxy,
        "totp_secret": totp_secret if enable_2fa else "",
        "twofa_code": twofa_code if enable_2fa else ""
    }

    try:
        get_ig_client(temp_acc)
    except Exception as e:
        add_log(username, "ERR", f"Échec connexion : {str(e)}")
        return jsonify({"error": f"Échec de connexion Instagram : {str(e)}"}), 400

    data = load_data()
    # Remplace si le compte existe déjà
    data["accounts"] = [a for a in data["accounts"] if a["username"] != username]

    new_account = {
        "id": str(uuid.uuid4()),
        "username": username,
        "password": password,
        "proxy": proxy,
        "ip": detected_ip or ("Proxy configuré" if proxy else "Directe"),
        "has_2fa": enable_2fa,
        "totp_secret": totp_secret if enable_2fa else "",
        "twofa_code": twofa_code if enable_2fa else "",
        "status": "Connecté",
        "posts_sent": 0
    }
    data["accounts"].append(new_account)
    save_data(data)
    add_log(username, "AUTH", f"Compte connecté (2FA: {'Oui' if enable_2fa else 'Non'}).")
    return jsonify({"message": f"@{username} connecté avec succès."})


@app.route('/api/accounts/<acc_id>/check', methods=['POST'])
def check_account(acc_id):
    data = load_data()
    account = next((a for a in data["accounts"] if a["id"] == acc_id), None)
    if not account:
        return jsonify({"error": "Compte introuvable"}), 404

    session_path = os.path.join(SESSION_FOLDER, f"{account['username']}.json")
    cl = Client()
    if account.get("proxy"):
        cl.set_proxy(account["proxy"])

    try:
        if not os.path.exists(session_path):
            account["status"] = "Session absente"
            save_data(data)
            add_log(account["username"], "AUTH", "Session absente sur le disque.")
            return jsonify({"status": account["status"], "ok": False})

        cl.load_settings(session_path)
        cl.get_timeline_feed()
        account["status"] = "Connecté"
        save_data(data)
        add_log(account["username"], "AUTH", "Statut vérifié : session active.")
        return jsonify({"status": account["status"], "ok": True})
    except Exception as e:
        account["status"] = "À vérifier"
        save_data(data)
        add_log(account["username"], "ERR", f"Vérification échouée : {str(e)}")
        return jsonify({"status": account["status"], "ok": False})


@app.route('/api/accounts/<acc_id>', methods=['DELETE'])
def delete_account(acc_id):
    data = load_data()
    acc = next((a for a in data["accounts"] if a["id"] == acc_id), None)
    data["accounts"] = [a for a in data["accounts"] if a["id"] != acc_id]
    save_data(data)
    if acc:
        add_log(acc["username"], "AUTH", "Compte retiré de la liste.")
    return jsonify({"message": "Compte supprimé"})


@app.route('/api/schedule', methods=['POST'])
def schedule_post():
    account_id = request.form.get('account_id')
    caption = request.form.get('caption', '')
    mode = request.form.get('mode')
    file = request.files.get('media')

    if not account_id or not file:
        return jsonify({"error": "Compte et fichier média (image ou vidéo) requis."}), 400

    now = datetime.now()
    if mode == 'countdown':
        hours = int(request.form.get('hours', 0) or 0)
        minutes = int(request.form.get('minutes', 0) or 0)
        seconds = int(request.form.get('seconds', 0) or 0)
        run_date = now + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    else:
        exact_time_str = request.form.get('exact_time')
        if not exact_time_str:
            return jsonify({"error": "Veuillez choisir une date et heure exacte."}), 400
        run_date = datetime.fromisoformat(exact_time_str)

    if run_date <= now:
        return jsonify({"error": "L'heure programmée doit être dans le futur."}), 400

    filename = f"{uuid.uuid4()}_{secure_filename(file.filename)}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    post_id = str(uuid.uuid4())
    data = load_data()
    account = next((a for a in data["accounts"] if a["id"] == account_id), None)

    new_post = {
        "id": post_id,
        "account_id": account_id,
        "username": account["username"] if account else "Inconnu",
        "media_path": filepath,
        "filename": file.filename,
        "caption": caption,
        "scheduled_time": run_date.isoformat(),
        "status": "En attente"
    }
    data["posts"].append(new_post)
    save_data(data)

    scheduler.add_job(execute_scheduled_post, 'date', run_date=run_date, args=[post_id], id=post_id)
    add_log(
        account["username"] if account else "system",
        "SCHED",
        f"Planifié '{file.filename}' pour {run_date.strftime('%d/%m %H:%M:%S')}."
    )
    return jsonify({"message": "Publication planifiée"})


@app.route('/api/posts/<post_id>', methods=['DELETE'])
def cancel_post(post_id):
    data = load_data()
    post = next((p for p in data["posts"] if p["id"] == post_id), None)
    data["posts"] = [p for p in data["posts"] if p["id"] != post_id]
    save_data(data)
    if scheduler.get_job(post_id):
        scheduler.remove_job(post_id)
    if post:
        add_log(post["username"], "SCHED", f"Publication '{post['filename']}' annulée.")
    return jsonify({"message": "Publication annulée"})


if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=5000)