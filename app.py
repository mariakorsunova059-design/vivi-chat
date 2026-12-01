from flask import Flask, render_template, request, jsonify, send_file
import time, base64, io, uuid, itertools

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 40 * 1024 * 1024


@app.errorhandler(413)
def too_large(e):
    return jsonify({"status": "error", "message": "Файл слишком большой (максимум ~12 МБ)"}), 413

# Хранилища данных в памяти сервера
# active_users = { username: {"avatar": base64, "last_seen": timestamp} }
active_users = {}
private_messages = []
msg_ids = itertools.count(1)  # сквозные id сообщений
pinned = {}  # { chat_id: id закреплённого сообщения }
# shared_videos = { "user1-user2": {"url": str, "status": str} }
shared_videos = {}
# media_store = { id: (mime, bytes) } — голосовые и кружки лежат отдельно,
# чтобы не гонять тяжёлые файлы при каждом обновлении чата
media_store = {}
MAX_MEDIA = 15 * 1024 * 1024  # 15 МБ на файл


def get_chat_id(u1, u2):
    return "-".join(sorted([u1, u2]))


def save_media(data_url):
    try:
        header, b64 = data_url.split(';base64,', 1)
        mime = header.split(':', 1)[1].split(';')[0]
        raw = base64.b64decode(b64)
    except Exception:
        return None
    if len(raw) > MAX_MEDIA or not (mime.startswith('audio/') or mime.startswith('video/')):
        return None
    mid = uuid.uuid4().hex
    media_store[mid] = (mime, raw)
    # не даём памяти раздуваться: храним максимум ~150 МБ, старые удаляем
    while sum(len(v[1]) for v in media_store.values()) > 150 * 1024 * 1024 and len(media_store) > 1:
        media_store.pop(next(iter(media_store)))
    return mid


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/media/<mid>')
def get_media(mid):
    item = media_store.get(mid)
    if not item:
        return "", 404
    mime, raw = item
    return send_file(io.BytesIO(raw), mimetype=mime, conditional=True)


# Фоновый пинг для автоматического обновления Онлайн-статуса
@app.route('/ping', methods=['POST'])
def ping():
    data = request.json
    username = data.get('username', '').strip()
    avatar = data.get('avatar', '')
    if username:
        if username not in active_users:
            active_users[username] = {"avatar": avatar, "last_seen": time.time()}
        else:
            active_users[username]["last_seen"] = time.time()
            if avatar:  # Если пришла аватарка, обновляем её в памяти
                active_users[username]["avatar"] = avatar
        return jsonify({"status": "success"}), 200
    return jsonify({"status": "error"}), 400


# Регистрация нового аккаунта
@app.route('/register', methods=['POST'])
def register():
    data = request.json
    username = data.get('username', '').strip()
    avatar = data.get('avatar', '')

    if not username:
        return jsonify({"status": "error", "message": "Имя не может быть пустым!"}), 400

    # Пользователь считается занятым, только если от него был пинг в последние 20 секунд
    if username in active_users and (time.time() - active_users[username]['last_seen'] < 20):
        return jsonify({"status": "error", "message": "Этот юзернейм сейчас занят!"}), 400

    active_users[username] = {"avatar": avatar, "last_seen": time.time()}
    return jsonify({"status": "success"}), 200


# Поиск пользователя по юзернейму
@app.route('/search_user', methods=['POST'])
def search_user():
    data = request.json
    username = data.get('username', '').strip()
    if username in active_users:
        is_online = (time.time() - active_users[username]['last_seen']) < 20
        return jsonify({
            "status": "success",
            "username": username,
            "avatar": active_users[username]['avatar'],
            "online": is_online,
            "last_seen": active_users[username]['last_seen']
        }), 200
    return jsonify({"status": "error", "message": "Пользователь не найден"}), 404


# Получение переписки и данных плеера видео
@app.route('/get_private_messages', methods=['POST'])
def get_messages():
    data = request.json
    me = data.get('me')
    with_user = data.get('with_user')
    if not me or not with_user:
        return jsonify({"messages": [], "video": {"url": "", "status": ""}})

    chat_id = get_chat_id(me, with_user)

    chat_history = [
        m for m in private_messages
        if (m['from'] == me and m['to'] == with_user) or (m['from'] == with_user and m['to'] == me)
    ]
    video_data = shared_videos.get(chat_id, {"url": "", "status": ""})
    return jsonify({"messages": chat_history, "video": video_data, "pinned": pinned.get(chat_id)})


# Отправка личного сообщения / стикера / голосового / кружка
@app.route('/send_private_message', methods=['POST'])
def send_message():
    data = request.json
    from_user = data.get('from')
    to_user = data.get('to')
    text = data.get('text', '')
    is_sticker = data.get('is_sticker', False)
    is_voice = data.get('is_voice', False)
    is_circle = data.get('is_circle', False)
    is_video = data.get('is_video', False)

    if from_user and to_user:
        if is_voice or is_circle or is_video:
            mid = save_media(text)
            if not mid:
                return jsonify({"status": "error", "message": "Не удалось обработать файл (слишком большой или повреждён)"}), 400
            text = f"/media/{mid}"

        avatar_url = active_users.get(from_user, {}).get('avatar', '')
        private_messages.append({
            'from': from_user,
            'to': to_user,
            'text': text,
            'avatar': avatar_url,
            'is_sticker': is_sticker,
            'is_voice': is_voice,
            'is_circle': is_circle,
            'is_video': is_video,
            'id': next(msg_ids),
            'reply_to': data.get('reply_to'),
            'hearts': [],
            'forwarded_from': None
        })
        return jsonify({"status": "success"}), 200
    return jsonify({"status": "error"}), 400


# Синхронизация совместного видео
@app.route('/share_video', methods=['POST'])
def share_video():
    data = request.json
    me = data.get('me')
    with_user = data.get('with_user')
    url = data.get('url', '')
    status_text = data.get('status', '')

    chat_id = get_chat_id(me, with_user)
    shared_videos[chat_id] = {"url": url, "status": status_text}
    return jsonify({"status": "success"}), 200


def find_msg(mid):
    for m in reversed(private_messages):
        if m.get('id') == mid:
            return m
    return None


# Реакция-сердечко (повторный запрос снимает реакцию)
@app.route('/react', methods=['POST'])
def react():
    data = request.json
    m = find_msg(data.get('id'))
    user = data.get('user')
    if not m or not user:
        return jsonify({"status": "error"}), 400
    hearts = m.setdefault('hearts', [])
    if user in hearts:
        hearts.remove(user)
    else:
        hearts.append(user)
    return jsonify({"status": "success"}), 200


# Закрепить / открепить сообщение в чате
@app.route('/pin', methods=['POST'])
def pin():
    data = request.json
    me = data.get('me')
    with_user = data.get('with_user')
    mid = data.get('id')
    if not me or not with_user or mid is None:
        return jsonify({"status": "error"}), 400
    cid = get_chat_id(me, with_user)
    if pinned.get(cid) == mid:
        pinned.pop(cid, None)
    else:
        pinned[cid] = mid
    return jsonify({"status": "success"}), 200


# Переслать сообщение в другой чат
@app.route('/forward', methods=['POST'])
def forward():
    data = request.json
    me = data.get('from')
    to = data.get('to')
    src = find_msg(data.get('id'))
    if not me or not to or not src or me not in (src['from'], src['to']):
        return jsonify({"status": "error"}), 400
    new = {k: src.get(k, False) for k in ('is_sticker', 'is_voice', 'is_circle', 'is_video')}
    new.update({
        'id': next(msg_ids),
        'from': me,
        'to': to,
        'text': src['text'],
        'avatar': active_users.get(me, {}).get('avatar', ''),
        'reply_to': None,
        'hearts': [],
        'forwarded_from': src.get('forwarded_from') or src['from']
    })
    private_messages.append(new)
    return jsonify({"status": "success"}), 200


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
