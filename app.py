import os
import random
import sqlite3
import string
import time
from flask import Flask, jsonify, redirect, render_template, request, session
from flask_socketio import SocketIO, close_room, emit, join_room, leave_room
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'rahasia-quiz-flow-lokal')

# ping_timeout dilonggarkan ke 15 detik agar sinyal HP yang berkedip tidak mudah disconnect
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    ping_timeout=15,
    ping_interval=10
)

DB_NAME = 'quizflow.db'
DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
USE_POSTGRES = bool(DATABASE_URL)

active_games = {}


# --- INISIALISASI & HELPER DATABASE (SQLITE LOKAL / POSTGRESQL ONLINE) ---
def get_db():
    if USE_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row

        dsn = DATABASE_URL
        if 'sslmode=' not in dsn:
            separator = '&' if '?' in dsn else '?'
            dsn = f"{dsn}{separator}sslmode=require"
        return psycopg.connect(dsn, row_factory=dict_row)

    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn


def run_query(conn, sql, params=(), fetchone=False, fetchall=False, returning_id=False):
    if USE_POSTGRES:
        sql = sql.replace('?', '%s')
        if returning_id:
            sql = sql.rstrip().rstrip(';') + ' RETURNING id'

    cur = conn.cursor()
    cur.execute(sql, params)

    if returning_id:
        if USE_POSTGRES:
            row = cur.fetchone()
            return row['id'] if row else None
        return cur.lastrowid

    if fetchone:
        return cur.fetchone()
    if fetchall:
        return cur.fetchall()
    return None


def init_db():
    conn = get_db()
    cur = conn.cursor()

    if USE_POSTGRES:
        cur.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS quizzes (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users (id),
                title TEXT NOT NULL
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS questions (
                id SERIAL PRIMARY KEY,
                quiz_id INTEGER NOT NULL REFERENCES quizzes (id),
                question_text TEXT NOT NULL,
                opt_a TEXT NOT NULL,
                opt_b TEXT NOT NULL,
                opt_c TEXT NOT NULL,
                opt_d TEXT NOT NULL,
                correct_answer TEXT NOT NULL
            )
        ''')
    else:
        cur.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS quizzes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                title TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
        ''')
        cols = [row['name'] for row in cur.execute('PRAGMA table_info(quizzes)').fetchall()]
        if 'user_id' not in cols:
            cur.execute('ALTER TABLE quizzes ADD COLUMN user_id INTEGER')

        cur.execute('''
            CREATE TABLE IF NOT EXISTS questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quiz_id INTEGER NOT NULL,
                question_text TEXT NOT NULL,
                opt_a TEXT NOT NULL,
                opt_b TEXT NOT NULL,
                opt_c TEXT NOT NULL,
                opt_d TEXT NOT NULL,
                correct_answer TEXT NOT NULL,
                FOREIGN KEY (quiz_id) REFERENCES quizzes (id)
            )
        ''')

    conn.commit()
    conn.close()


# --- RUTE HALAMAN WEB ---
@app.route('/')
def home_page():
    return render_template('index.html')


@app.route('/login')
def login_page():
    if 'user_id' in session:
        return redirect('/host')
    return render_template('login.html')


@app.route('/logout')
def logout_page():
    session.clear()
    return redirect('/')


@app.route('/host')
def host_page():
    if 'user_id' not in session:
        return redirect('/login')
    return render_template('host.html', username=session.get('username'))


@app.route('/player')
def player_page():
    return render_template('player.html')


# --- RUTE API AKUN HOST (REGISTER & LOGIN) ---
@app.route('/api/register', methods=['POST'])
def register_user():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '')

    if len(username) < 3 or len(password) < 4:
        return jsonify({'error': 'Username minimal 3 karakter dan password minimal 4 karakter.'}), 400

    conn = get_db()
    existing = run_query(
        conn, 'SELECT id FROM users WHERE LOWER(username) = LOWER(?)', (username,), fetchone=True
    )
    if existing:
        conn.close()
        return jsonify({'error': 'Username sudah dipakai, silakan gunakan nama lain.'}), 409

    pw_hash = generate_password_hash(password)
    user_id = run_query(
        conn,
        'INSERT INTO users (username, password_hash) VALUES (?, ?)',
        (username, pw_hash),
        returning_id=True
    )
    conn.commit()
    conn.close()

    session['user_id'] = user_id
    session['username'] = username
    return jsonify({'message': 'Akun berhasil dibuat!', 'username': username}), 201


@app.route('/api/login', methods=['POST'])
def login_user():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '')

    conn = get_db()
    user = run_query(
        conn, 'SELECT * FROM users WHERE LOWER(username) = LOWER(?)', (username,), fetchone=True
    )
    conn.close()

    if (not user) or (not check_password_hash(user['password_hash'], password)):
        return jsonify({'error': 'Username atau password salah!'}), 401

    session['user_id'] = user['id']
    session['username'] = user['username']
    return jsonify({'message': 'Login berhasil!', 'username': user['username']})


# --- RUTE API CRUD KUIS & SOAL (TERISOLASI PER HOST) ---
@app.route('/api/quizzes', methods=['GET'])
def get_quizzes():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Silakan login terlebih dahulu.'}), 401

    conn = get_db()
    quizzes = run_query(
        conn, 'SELECT * FROM quizzes WHERE user_id = ? ORDER BY id DESC', (user_id,), fetchall=True
    )
    result = []

    for q in quizzes:
        questions = run_query(
            conn, 'SELECT * FROM questions WHERE quiz_id = ? ORDER BY id ASC', (q['id'],), fetchall=True
        )

        q_list = []
        for item in questions:
            q_list.append({
                'id': item['id'],
                'question': item['question_text'],
                'options': [item['opt_a'], item['opt_b'], item['opt_c'], item['opt_d']],
                'answer': item['correct_answer']
            })

        result.append({
            'id': q['id'],
            'title': q['title'],
            'questions': q_list
        })

    conn.close()
    return jsonify(result)


@app.route('/api/quizzes', methods=['POST'])
def create_quiz():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Silakan login terlebih dahulu.'}), 401

    data = request.get_json() or {}
    title = data.get('title', '').strip()
    questions = data.get('questions', [])

    if (not title) or (not questions):
        return jsonify({'error': 'Judul kuis dan minimal 1 soal wajib diisi!'}), 400

    conn = get_db()
    quiz_id = run_query(
        conn,
        'INSERT INTO quizzes (user_id, title) VALUES (?, ?)',
        (user_id, title),
        returning_id=True
    )

    for item in questions:
        opts = item['options']
        run_query(
            conn,
            '''
            INSERT INTO questions (quiz_id, question_text, opt_a, opt_b, opt_c, opt_d, correct_answer)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''',
            (quiz_id, item['question'], opts[0], opts[1], opts[2], opts[3], item['answer'])
        )

    conn.commit()
    conn.close()
    return jsonify({'message': 'Kuis berhasil disimpan!', 'id': quiz_id}), 201


@app.route('/api/quizzes/<int:quiz_id>', methods=['PUT'])
def update_quiz(quiz_id):
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Silakan login terlebih dahulu.'}), 401

    data = request.get_json() or {}
    title = data.get('title', '').strip()
    questions = data.get('questions', [])

    if (not title) or (not questions):
        return jsonify({'error': 'Judul kuis dan minimal 1 soal wajib diisi!'}), 400

    conn = get_db()
    owned = run_query(
        conn, 'SELECT id FROM quizzes WHERE id = ? AND user_id = ?', (quiz_id, user_id), fetchone=True
    )
    if not owned:
        conn.close()
        return jsonify({'error': 'Akses ditolak: kuis tidak ditemukan atau bukan milik Anda!'}), 403

    run_query(conn, 'UPDATE quizzes SET title = ? WHERE id = ? AND user_id = ?', (title, quiz_id, user_id))
    run_query(conn, 'DELETE FROM questions WHERE quiz_id = ?', (quiz_id,))

    for item in questions:
        opts = item['options']
        run_query(
            conn,
            '''
            INSERT INTO questions (quiz_id, question_text, opt_a, opt_b, opt_c, opt_d, correct_answer)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''',
            (quiz_id, item['question'], opts[0], opts[1], opts[2], opts[3], item['answer'])
        )

    conn.commit()
    conn.close()
    return jsonify({'message': 'Kuis berhasil diperbarui!'})


@app.route('/api/quizzes/<int:quiz_id>', methods=['DELETE'])
def delete_quiz(quiz_id):
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Silakan login terlebih dahulu.'}), 401

    conn = get_db()
    owned = run_query(
        conn, 'SELECT id FROM quizzes WHERE id = ? AND user_id = ?', (quiz_id, user_id), fetchone=True
    )
    if not owned:
        conn.close()
        return jsonify({'error': 'Akses ditolak: kuis tidak ditemukan atau bukan milik Anda!'}), 403

    run_query(conn, 'DELETE FROM questions WHERE quiz_id = ?', (quiz_id,))
    run_query(conn, 'DELETE FROM quizzes WHERE id = ? AND user_id = ?', (quiz_id, user_id))
    conn.commit()
    conn.close()
    return jsonify({'message': 'Kuis berhasil dihapus!'})


# --- FUNGSI BANTU GAME REAL-TIME ---
def generate_pin():
    while True:
        pin = ''.join(random.choices(string.digits, k=6))
        if pin not in active_games:
            return pin


# [REVISI] Helper menghitung pemain yang masih terhubung (online) & yang sudah menjawab
def get_active_stats(game):
    active_sids = {
        sid for sid, p in game['players'].items() if p.get('connected', True)
    }
    active_answered = len(game['answered_sids'] & active_sids)
    return active_sids, active_answered, len(active_sids)


def finish_current_question(pin, reason_message):
    game = active_games.get(pin)
    if (not game) or (game['status'] != 'QUESTION'):
        return

    game['status'] = 'TIME_UP'
    q_data = game['questions'][game['current_question']]

    # [REVISI] Kirim status timeout hanya ke pemain yang masih terhubung
    for player_sid, player_info in list(game['players'].items()):
        if player_info.get('connected', True) and (player_sid not in game['answered_sids']):
            socketio.emit('answer_received', {
                'is_correct': False,
                'points': 0,
                'total_score': player_info['score'],
                'timed_out': True
            }, to=player_sid)

    socketio.emit('show_correct_answer', {
        'message': reason_message,
        'correct_answer': q_data['answer']
    }, to=game['host_sid'])

    socketio.emit('time_up', {
        'message': reason_message,
        'correct_answer': q_data['answer']
    }, to=pin)


def run_question_timer(pin, q_idx, duration=15):
    for remaining in range(duration, -1, -1):
        game = active_games.get(pin)
        if (not game) or (game['current_question'] != q_idx) or (game['status'] != 'QUESTION'):
            return

        socketio.emit('timer_update', {'remaining': remaining}, to=pin)

        if remaining == 0:
            finish_current_question(pin, 'Waktu habis!')
            return

        socketio.sleep(1)


def start_question_round(pin, q_idx):
    game = active_games.get(pin)
    if not game:
        return

    q_data = game['questions'][q_idx]
    questions = game['questions']
    game['status'] = 'QUESTION'
    game['question_start_time'] = time.time()
    game['answered_sids'].clear()

    # [REVISI] Kirim soal & hitung total hanya untuk pemain yang masih online
    active_sids, _, total_active = get_active_stats(game)

    socketio.emit('new_question_host', {
        'question': q_data['question'],
        'options': q_data['options'],
        'total_players': total_active,
        'q_number': q_idx + 1,
        'total_questions': len(questions)
    }, to=game['host_sid'])

    for player_sid in list(active_sids):
        socketio.emit('new_question_player', {
            'question': q_data['question'],
            'options': q_data['options'],
            'q_number': q_idx + 1,
            'total_questions': len(questions)
        }, to=player_sid)

    socketio.start_background_task(run_question_timer, pin, q_idx, 15)


def run_prepare_countdown(pin, q_idx, duration=5):
    for remaining in range(duration, 0, -1):
        game = active_games.get(pin)
        if (not game) or (game['current_question'] != q_idx) or (game['status'] != 'COUNTDOWN'):
            return

        socketio.emit('prepare_timer_update', {'remaining': remaining}, to=pin)
        socketio.sleep(1)

    game = active_games.get(pin)
    if (not game) or (game['current_question'] != q_idx) or (game['status'] != 'COUNTDOWN'):
        return

    start_question_round(pin, q_idx)


# --- EVENT WEBSOCKET ---
@socketio.on('create_game')
def handle_create_game(data):
    user_id = session.get('user_id')
    if not user_id:
        emit('create_error', {'message': 'Sesi login tidak valid, silakan login ulang.'}, to=request.sid)
        return

    quiz_id = data.get('quiz_id')
    direct_questions = data.get('questions')
    title = data.get('title', 'Kuis Tanpa Judul').strip()
    questions = []

    if quiz_id is not None:
        conn = get_db()
        quiz = run_query(
            conn, 'SELECT * FROM quizzes WHERE id = ? AND user_id = ?', (quiz_id, user_id), fetchone=True
        )
        rows = run_query(
            conn, 'SELECT * FROM questions WHERE quiz_id = ? ORDER BY id ASC', (quiz_id,), fetchall=True
        )
        conn.close()

        if (not quiz) or (not rows):
            emit('create_error', {'message': 'Kuis tidak ditemukan atau bukan milik Anda!'}, to=request.sid)
            return

        title = quiz['title']
        for r in rows:
            questions.append({
                'question': r['question_text'],
                'options': [r['opt_a'], r['opt_b'], r['opt_c'], r['opt_d']],
                'answer': r['correct_answer']
            })
    elif direct_questions:
        for item in direct_questions:
            questions.append({
                'question': item['question'],
                'options': item['options'],
                'answer': item['answer']
            })
    else:
        emit('create_error', {'message': 'Soal kuis belum tersedia!'}, to=request.sid)
        return

    pin = generate_pin()
    join_room(pin)

    active_games[pin] = {
        'host_sid': request.sid,
        'quiz_title': title,
        'questions': questions,
        'players': {},
        'current_question': -1,
        'status': 'LOBBY',
        'answered_sids': set()
    }

    emit('game_created', {
        'pin': pin,
        'title': title,
        'total_questions': len(questions)
    }, to=request.sid)


@socketio.on('player_join')
def handle_player_join(data):
    pin = str(data.get('pin', '')).strip()
    name = str(data.get('name', '')).strip()

    if not name:
        emit('join_error', {'message': 'Nama wajib diisi!'}, to=request.sid)
        return

    if (pin in active_games) and (active_games[pin]['status'] == 'LOBBY'):
        join_room(pin)
        active_games[pin]['players'][request.sid] = {
            'name': name,
            'score': 0,
            'correct_count': 0,
            'connected': True
        }
        emit('join_success', {'pin': pin, 'name': name}, to=request.sid)
        emit('update_lobby', {'players': active_games[pin]['players']}, to=active_games[pin]['host_sid'])
    else:
        emit('join_error', {'message': 'PIN salah atau kuis sudah dimulai!'}, to=request.sid)


@socketio.on('next_question')
def handle_next_question(data):
    pin = data.get('pin')
    game = active_games.get(pin)

    if (not game) or (game['host_sid'] != request.sid):
        return

    _, _, total_active = get_active_stats(game)
    if game['status'] == 'LOBBY' and total_active < 1:
        emit('start_error', {
            'message': 'Minimal harus ada 1 player di dalam room untuk memulai kuis!'
        }, to=request.sid)
        return

    if game['status'] == 'COUNTDOWN':
        return

    game['current_question'] += 1
    q_idx = game['current_question']
    questions = game['questions']

    if q_idx < len(questions):
        game['status'] = 'COUNTDOWN'
        emit('prepare_question', {
            'q_number': q_idx + 1,
            'total_questions': len(questions),
            'countdown': 5
        }, to=pin)

        socketio.start_background_task(run_prepare_countdown, pin, q_idx, 5)
    else:
        game['status'] = 'FINISHED'
        total_q = len(questions)
        sorted_players = sorted(
            [
                {
                    'sid': sid,
                    'name': p['name'],
                    'score': p['score'],
                    'correct_count': p.get('correct_count', 0),
                    'connected': p.get('connected', True)
                }
                for sid, p in game['players'].items()
            ],
            key=lambda x: (x['score'], x['correct_count']),
            reverse=True
        )

        # Leaderboard publik untuk Host (tanpa jumlah benar per pemain)
        top_10 = [
            {
                'rank': idx + 1,
                'name': p['name'],
                'score': p['score'],
                'connected': p['connected']
            }
            for idx, p in enumerate(sorted_players[:10])
        ]
        emit('game_over_host', {'leaderboard': top_10}, to=game['host_sid'])

        # Leaderboard publik untuk Player (tanpa jumlah benar pemain lain)
        full_board = [
            {
                'rank': idx + 1,
                'name': p['name'],
                'score': p['score'],
                'connected': p['connected']
            }
            for idx, p in enumerate(sorted_players)
        ]
        # my_correct & total_questions hanya dikirim secara pribadi ke socket pemain tersebut
        for idx, p in enumerate(sorted_players):
            if p['connected']:
                emit('game_over_player', {
                    'leaderboard': full_board,
                    'my_rank': idx + 1,
                    'my_score': p['score'],
                    'my_correct': p['correct_count'],
                    'total_questions': total_q
                }, to=p['sid'])


@socketio.on('submit_answer')
def handle_submit_answer(data):
    pin = data.get('pin')
    chosen_answer = data.get('answer')
    game = active_games.get(pin)

    if (not game) or (game['status'] != 'QUESTION'):
        return

    # [REVISI] Tolak jika pemain tidak ada, sudah offline, atau sudah menjawab
    if (
        (request.sid not in game['players'])
        or (not game['players'][request.sid].get('connected', True))
        or (request.sid in game['answered_sids'])
    ):
        return

    game['answered_sids'].add(request.sid)

    q_data = game['questions'][game['current_question']]
    time_taken = time.time() - game['question_start_time']
    is_correct = (chosen_answer == q_data['answer'])

    points = 0
    if is_correct:
        ratio = max(0, (15 - time_taken) / 15)
        points = int(500 + (500 * ratio))
        game['players'][request.sid]['score'] += points
        game['players'][request.sid]['correct_count'] += 1

    emit('answer_received', {
        'is_correct': is_correct,
        'points': points,
        'total_score': game['players'][request.sid]['score'],
        'timed_out': False
    }, to=request.sid)

    # [REVISI] Hitung progres hanya berdasarkan pemain yang masih online
    _, active_answered, total_active = get_active_stats(game)
    emit('update_progress', {
        'answered': active_answered,
        'total': total_active
    }, to=game['host_sid'])

    if (total_active > 0) and (active_answered >= total_active):
        finish_current_question(pin, 'Semua pemain aktif sudah menjawab!')


@socketio.on('close_room')
def handle_close_room(data):
    pin = data.get('pin')
    game = active_games.get(pin)

    if (game is not None) and (game['host_sid'] == request.sid):
        emit('room_closed', {'message': 'Guru telah menutup room kuis.'}, to=pin)
        close_room(pin)
        del active_games[pin]


@socketio.on('disconnect')
def handle_disconnect():
    for pin, game in list(active_games.items()):
        if game['host_sid'] == request.sid:
            emit('room_closed', {'message': 'Koneksi guru terputus, room ditutup.'}, to=pin)
            close_room(pin)
            del active_games[pin]
            break

        elif request.sid in game['players']:
            # [REVISI] Di LOBBY pemain dihapus; setelah kuis berjalan ditandai offline agar skor tetap ada
            if game['status'] == 'LOBBY':
                left_player = game['players'].pop(request.sid)
                game['answered_sids'].discard(request.sid)
                leave_room(pin)

                _, active_answered, total_active = get_active_stats(game)
                emit('update_lobby', {'players': game['players']}, to=game['host_sid'])
                emit('player_left', {
                    'name': left_player['name'],
                    'total_players': total_active,
                    'answered': active_answered
                }, to=game['host_sid'])
            else:
                player = game['players'][request.sid]
                player['connected'] = False
                leave_room(pin)

                _, active_answered, total_active = get_active_stats(game)
                emit('player_left', {
                    'name': player['name'],
                    'total_players': total_active,
                    'answered': active_answered
                }, to=game['host_sid'])

                if game['status'] == 'QUESTION':
                    emit('update_progress', {
                        'answered': active_answered,
                        'total': total_active
                    }, to=game['host_sid'])

                    if (total_active > 0) and (active_answered >= total_active):
                        finish_current_question(pin, 'Semua pemain aktif sudah menjawab!')
                    elif total_active == 0:
                        finish_current_question(pin, 'Semua pemain aktif telah terputus.')
            break


init_db()

if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', debug=True, port=5000)
