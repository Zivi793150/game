# -*- coding: utf-8 -*-
import json
import logging
import os
import random
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Optional, List, Dict, Any, Tuple

from flask import Flask, request, jsonify, session, send_from_directory
from flask_cors import CORS
from flask_socketio import SocketIO, emit, join_room, leave_room
from peewee import (
    SqliteDatabase, Model, CharField, IntegerField, TextField,
    DateTimeField, ForeignKeyField, CompositeKey
)
from werkzeug.security import generate_password_hash, check_password_hash

# =============================================================================
# КОНСТАНТЫ И КОНФИГУРАЦИЯ
# =============================================================================

COLS: int = 14
ROWS: int = 15
DATABASE: str = 'users.db'
LOG_FILE: str = 'logs/gamekw.log'
MAX_LOG_SIZE: int = 10 * 1024 * 1024
LOG_BACKUP_COUNT: int = 5

SHIP_TYPES_CONFIG: List[Dict[str, Any]] = [
    {'code': 'БДК', 'count': 2}, {'code': 'КР', 'count': 6},
    {'code': 'А', 'count': 1}, {'code': 'С', 'count': 1},
    {'code': 'ТН', 'count': 1}, {'code': 'Л', 'count': 2},
    {'code': 'ЭС', 'count': 6}, {'code': 'М', 'count': 6},
    {'code': 'СМ', 'count': 1}, {'code': 'Ф', 'count': 6},
    {'code': 'ТК', 'count': 6}, {'code': 'Т', 'count': 6},
    {'code': 'ТР', 'count': 6}, {'code': 'СТ', 'count': 6},
    {'code': 'ПЛ', 'count': 1}, {'code': 'КРПЛ', 'count': 1},
    {'code': 'АБ', 'count': 1}, {'code': 'ВМБ', 'count': 2},
]

SHIP_STRENGTH_MAP: Dict[str, int] = {
    'БДК': 15, 'Л': 14, 'АБ': 13, 'КРПЛ': 12, 'КР': 11,
    'А': 10, 'ЭС': 9, 'ПЛ': 8, 'Ф': 7, 'ТК': 6,
    'ТР': 5, 'ТН': 4, 'С': 3, 'СТ': 2, 'Т': 1,
    'М': 1, 'СМ': 0, 'ВМБ': 0,
}

# Групповой рейтинг по правилам игры Адмирал (от слабейшего к сильнейшему).
# Ключ — кортеж отсортированных типов (например, ('КР','КР','КР') для трёх крейсеров).
# Значение — позиция в рейтинге (1 = слабейший). Чем выше число — тем сильнее группа.
# Рейтинг включает и одиночные корабли, и группы 2-3 корабля.
# Рейтинг соответствует официальным правилам игры Адмирал
GROUP_RANK: Dict[Tuple[str, ...], int] = {}
_ranking_order: List[Tuple[str, ...]] = [
    # Группы 2-3 корабля и одиночные фишки (от слабейшей к сильнейшей).
    # Согласно официальным правилам игры Адмирал
    ('СТ',),                          # 1
    ('СТ', 'СТ'),                     # 2
    ('ТР', 'ТР'),                     # 3
    ('ПЛ',),                          # 4
    ('ТК', 'ТК'),                     # 5
    ('ТК', 'ТК', 'ТК'),               # 6
    ('Ф',),                           # 7
    ('ЭС',),                          # 8
    ('Ф', 'Ф'),                       # 9
    ('Л',),                           # 10
    ('КР',),                          # 11
    ('ЭС', 'ЭС'),                     # 12
    ('Ф', 'Ф', 'Ф'),                  # 13
    ('Л', 'ЭС'),                      # 14: Л+ЭС
    ('ЭС', 'ЭС', 'ЭС'),               # 15
    ('БДК',),                         # 16
    ('Л', 'Л'),                       # 17
    ('КР', 'КР'),                     # 18
    ('Л', 'ЭС', 'ЭС'),                # 19: Л+2ЭС
    ('Л', 'Л', 'ЭС'),                 # 20: 2Л+ЭС
    ('А',),                           # 21
    ('КР', 'КР', 'КР'),               # 22
    ('БДК', 'БДК'),                   # 23 - самая сильная группа
]
for _i, _key in enumerate(_ranking_order):
    GROUP_RANK[_key] = _i + 1
del _i, _key, _ranking_order

def _group_rank(ships: List[Dict[str, Any]], revealed_n: int) -> int:
    """Возвращает позицию в групповом рейтинге для первых revealed_n кораблей.
    Если revealed_n == 0 — ранг 0 (ничего не показано).
    Если revealed_n >= 1 — типы первых revealed_n кораблей сортируются,
    ищется в GROUP_RANK. Если комбинация не найдена (редкий случай),
    возвращается сумма индивидуальных сил (фолбэк), но не выше минимального
    известного ранга, чтобы одиночные неучтённые корабли не побеждали группы.
    """
    visible = (ships or [])[:max(0, revealed_n)]
    if not visible:
        return 0
    types = tuple(sorted(s.get('type', '') for s in visible))
    rank = GROUP_RANK.get(types)
    if rank is not None:
        return rank
    # Фолбэк: если комбинация не в таблице (например, смешанные цвета,
    # или неучтённые одиночные типы), используем сумму индивидуальных сил,
    # но капим сверху минимальным известным рангом.
    raw = sum(SHIP_STRENGTH_MAP.get(s.get('type', ''), 0) for s in visible)
    # Чтобы одиночный КРПЛ (сила 12) не обходил 2КР (ранг 18), капим.
    # Минимальный ранг в таблице = 1 (самый слабый), так что raw сила
    # НЕ ДОЛЖНА давать преимущество над известными комбинациями.
    # Возвращаем raw но с оговоркой: он не должен превышать
    # ранги известных групп. Ограничиваем raw значением 10 (ниже одиночного Л).
    return min(raw, 9)

# Цветовая система для групп:
#   зелёный (green)  — можно объединять только с зелёными
#   синий  (blue)    — можно объединять только с синими
#   красный (red)    — можно объединять только с красными
#   серый  (gray)    — нельзя включать в группу (индивидуальный корабль)
SHIP_COLORS: Dict[str, str] = {
    # Зелёные
    'СТ': 'green',
    'ТК': 'green',
    'ТР': 'green',
    'Ф': 'green',
    # Синие
    'ЭС': 'blue',
    'ПЛ': 'blue',
    'Л': 'blue',
    # Красные
    'КР': 'red',
    'БДК': 'red',
    'А': 'red',
    # Серый (индивидуальный, нельзя в группу)
    'КРПЛ': 'gray',
}

# Типы, которые могут входить в группы (есть цвет з/син/кр)
GROUPABLE_TYPES: set = {'СТ', 'ТК', 'ТР', 'ЭС', 'Ф', 'ПЛ', 'Л', 'КР', 'БДК', 'А'}
# Индивидуальные типы (не могут быть в группе)
INDIVIDUAL_TYPES: set = {'С', 'ТН', 'М', 'СМ', 'Т', 'КРПЛ', 'АБ', 'ВМБ'}

# =============================================================================
# ЛОГИРОВАНИЕ
# =============================================================================

def configure_logging() -> logging.Logger:
    log_level = logging.INFO if os.environ.get('FLASK_ENV') == 'production' else logging.DEBUG
    log_format = '%(asctime)s [%(levelname)s] %(name)s:%(funcName)s:%(lineno)d - %(message)s'
    is_production = os.environ.get('FLASK_ENV') == 'production'

    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(log_level)
    console_formatter = logging.Formatter(log_format, datefmt='%Y-%m-%d %H:%M:%S')
    console_handler.setFormatter(console_formatter)

    file_handler = None
    try:
        os.makedirs('logs', exist_ok=True)
        # На Windows ротация логов (RotatingFileHandler) может падать с WinError 32,
        # особенно при Flask debug reloader (два процесса держат один файл).
        # В dev-режиме пишем без ротации, а ротацию оставляем только для production.
        if is_production:
            file_handler = RotatingFileHandler(
                LOG_FILE,
                maxBytes=MAX_LOG_SIZE,
                backupCount=LOG_BACKUP_COUNT,
                encoding='utf-8'
            )
        else:
            file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')

        file_handler.setLevel(logging.INFO if is_production else logging.DEBUG)
        file_formatter = logging.Formatter(log_format, datefmt='%Y-%m-%d %H:%M:%S')
        file_handler.setFormatter(file_formatter)
    except Exception as e:
        print(f'Warning: Could not setup file logging: {e}')

    root_logger.setLevel(log_level)
    root_logger.addHandler(console_handler)
    if file_handler:
        root_logger.addHandler(file_handler)

    logging.getLogger('werkzeug').setLevel(logging.WARNING if is_production else logging.INFO)
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    logging.getLogger('peewee').setLevel(logging.WARNING)

    return logging.getLogger(__name__)


logger = configure_logging()

# =============================================================================
# ПОДКЛЮЧЕНИЕ К БД И МОДЕЛИ PEEWEE
# =============================================================================

# timeout — ждать блокировки БД до 30с вместо мгновенной ошибки "database is locked"
# при конкурентных записях из потоков gthread. WAL — быстрые конкурентные
# чтения+запись без взаимной блокировки (нужен для realtime под 1 воркером gthread).
db = SqliteDatabase(
    DATABASE,
    timeout=30,
    pragmas={
        'foreign_keys': 1,
        'journal_mode': 'wal',
        'busy_timeout': 30000,
        'synchronous': 1,
    }
)


class BaseModel(Model):
    class Meta:
        database = db


class User(BaseModel):
    email = CharField(unique=True)
    password = CharField()
    nickname = CharField()


class Queue(BaseModel):
    user = ForeignKeyField(User, unique=True, backref='queue_entry')
    timestamp = DateTimeField(default=datetime.now)


class Game(BaseModel):
    player1 = ForeignKeyField(User, null=True, backref='games_as_player1')
    player2 = ForeignKeyField(User, null=True, backref='games_as_player2')
    status = CharField()  # 'waiting', 'active', 'finished'
    invite_code = CharField(null=True, unique=True)
    created_at = DateTimeField(default=datetime.now)


class Stats(BaseModel):
    user = ForeignKeyField(User, primary_key=True, backref='stats')
    games_played = IntegerField(default=0)
    games_won = IntegerField(default=0)
    total_time_played = IntegerField(default=0)
    games_vs_friends = IntegerField(default=0)
    games_vs_random = IntegerField(default=0)
    wins_vs_friends = IntegerField(default=0)
    wins_vs_random = IntegerField(default=0)


class SetupStatus(BaseModel):
    game = ForeignKeyField(Game, backref='setup_statuses')
    user = ForeignKeyField(User)
    done = IntegerField(default=0)  # 0/1

    class Meta:
        primary_key = CompositeKey('game', 'user')


class BattleState(BaseModel):
    game = ForeignKeyField(Game, primary_key=True, backref='battle_state')
    positions = TextField()  # JSON
    current_turn_player = ForeignKeyField(User, null=True)
    move_start_time = IntegerField(default=0)
    total_time_p1 = IntegerField(default=900)
    total_time_p2 = IntegerField(default=900)
    status = CharField(default='TURN_P1')  # 'TURN_P1', 'TURN_P2', 'finished'


class PlayerShips(BaseModel):
    game = ForeignKeyField(Game)
    user = ForeignKeyField(User)
    ships = TextField()  # JSON

    class Meta:
        primary_key = CompositeKey('game', 'user')


class ChatMessage(BaseModel):
    game = ForeignKeyField(Game, backref='messages')
    user = ForeignKeyField(User)
    message = TextField()
    timestamp = DateTimeField(default=datetime.now)


class PlayerSearch(BaseModel):
    user = ForeignKeyField(User, primary_key=True, backref='search')
    nickname = CharField()
    status = CharField(default='searching')
    created_at = DateTimeField(default=datetime.now)


class OnlineUser(BaseModel):
    user = ForeignKeyField(User, primary_key=True, backref='online')
    nickname = CharField()
    last_activity = DateTimeField(default=datetime.now)
    is_searching = IntegerField(default=0)


class GameInvite(BaseModel):
    from_user = ForeignKeyField(User, backref='sent_invites')
    to_user = ForeignKeyField(User, backref='received_invites')
    game = ForeignKeyField(Game)
    status = CharField(default='pending')
    created_at = DateTimeField(default=datetime.now)


class GameTimer(BaseModel):
    game = ForeignKeyField(Game, primary_key=True, backref='timer')
    setup_start_time = IntegerField(default=0)
    setup_time_limit = IntegerField(default=900)
    turn_time_limit = IntegerField(default=30)
    total_time_p1 = IntegerField(default=900)
    total_time_p2 = IntegerField(default=900)
    current_turn_start_time = IntegerField(default=0)
    current_turn_player = ForeignKeyField(User, null=True)
    game_phase = CharField(default='setup')  # 'setup', 'battle'


class GamePause(BaseModel):
    game = ForeignKeyField(Game, backref='pauses')
    user = ForeignKeyField(User)
    pause_type = CharField()  # 'long', 'short'
    pause_start_time = IntegerField()
    pause_duration = IntegerField()
    is_active = IntegerField(default=1)


# =============================================================================
# УТИЛИТЫ (логирование, игровая логика) - без изменений
# =============================================================================

def log_request(endpoint: str, user_id: Optional[int] = None, extra_data: Optional[Dict[str, Any]] = None) -> None:
    context = {
        'endpoint': endpoint,
        'method': request.method,
        'user_id': user_id or session.get('user_id'),
        'ip': request.remote_addr,
        'user_agent': request.user_agent.string[:100] if request.user_agent else 'Unknown'
    }
    if extra_data:
        context.update(extra_data)
    logger.info(f"🌐 API Request: {endpoint}", extra={'context': context})


def log_user_action(action: str, user_id: int, details: Optional[Dict[str, Any]] = None) -> None:
    context = {'action': action, 'user_id': user_id, 'timestamp': int(time.time())}
    if details:
        context.update(details)
    logger.info(f"👤 User Action: {action} (User: {user_id})", extra={'context': context})


def log_game_event(event: str, game_id: int, user_id: Optional[int] = None,
                   details: Optional[Dict[str, Any]] = None) -> None:
    context = {'event': event, 'game_id': game_id, 'user_id': user_id, 'timestamp': int(time.time())}
    if details:
        context.update(details)
    logger.info(f"🎮 Game Event: {event} (Game: {game_id})", extra={'context': context})


def get_ship_strength(ship_type: str) -> int:
    return SHIP_STRENGTH_MAP.get(ship_type, 1)


def is_movable(ship: Dict[str, Any], battle_data: Optional[Dict[str, Any]] = None, user_id: Optional[int] = None) -> bool:
    """Проверяет, может ли корабль двигаться.
    
    Особые правила:
    - ВМБ, СМ - неподвижны
    - Т (торпеда) - неподвижна, но может двигаться когда рядом торпедный катер (ТК)
    - С (самолет) - неподвижен, но может двигаться когда рядом авианосец (А)
    """
    if not ship.get('alive', True):
        return False
    ship_type = ship['type']
    if ship_type in ('ВМБ', 'СМ'):
        return False
    
    # Специальные юниты могут двигаться только когда рядом их носитель
    if ship_type == 'Т':  # Торпеда - может двигаться рядом с торпедным катером
        if battle_data and user_id is not None:
            return _is_near_carrier(battle_data, user_id, ship, 'ТК')
        return False
    elif ship_type == 'С':  # Самолет - может двигаться рядом с авианосцем
        if battle_data and user_id is not None:
            return _is_near_carrier(battle_data, user_id, ship, 'А')
        return False
    elif ship_type == 'М':  # Мина - НЕ может двигаться самостоятельно.
        # Она не является управляемой фишкой и не имеет movement handler.
        return False
    
    return True


def _is_near_carrier(battle_data: Dict[str, Any], user_id: int, ship: Dict[str, Any], carrier_type: str) -> bool:
    """Проверяет, находится ли корабль рядом с носителем указанного типа."""
    my_ships = battle_data.get('positions', {}).get(str(user_id), [])
    ship_x, ship_y = ship.get('x'), ship.get('y')
    
    for other_ship in my_ships:
        if other_ship.get('alive') and other_ship.get('type') == carrier_type:
            other_x, other_y = other_ship.get('x'), other_ship.get('y')
            dx = abs(ship_x - other_x)
            dy = abs(ship_y - other_y)
            # Рядом (в одной из 8 соседних клеток, включая диагональ)
            if max(dx, dy) == 1 and not (dx == 0 and dy == 0):
                return True
    return False


def _is_special_unit_attack_position(ship: Dict[str, Any], battle_data: Dict[str, Any], owner_id: int, carrier_type: str, game: Any) -> bool:
    """Проверяет, стоит ли спец-юнит строго впереди своего носителя."""
    my_ships = battle_data.get('positions', {}).get(str(owner_id), [])
    owner_is_p1 = owner_id == game.player1_id
    ship_x, ship_y = ship.get('x'), ship.get('y')

    for carrier in my_ships:
        if not carrier.get('alive', True) or carrier.get('type') != carrier_type:
            continue

        dx = ship_x - carrier.get('x')
        dy = ship_y - carrier.get('y')
        if abs(dx) + abs(dy) != 1:
            continue

        # В атакующей позиции спец-юнит находится по прямой впереди носителя.
        if dx == 0:
            if owner_is_p1 and dy == 1:
                return True
            if not owner_is_p1 and dy == -1:
                return True

    return False


def get_movement_range(ship_type: str) -> int:
    return 2 if ship_type == 'ТК' else 1


def get_attack_range(ship: Dict[str, Any]) -> int:
    return 1


def resolve_special_interaction(attacker_type: str, defender_type: str) -> str:
    if attacker_type == 'ПЛ' and defender_type in ('БДК', 'А'):
        return 'attacker'
    if attacker_type in ('БДК', 'А') and defender_type == 'ПЛ':
        return 'defender'
    if attacker_type == 'КРПЛ' and defender_type == 'КР':
        return 'attacker'
    if attacker_type == 'КР' and defender_type == 'КРПЛ':
        return 'defender'
    if attacker_type == 'ТН' or defender_type == 'ТН':
        return 'both'
    if defender_type == 'М':
        return 'attacker_mines_owner_loses_turn' if attacker_type == 'ТР' else 'both'
    if attacker_type == 'М':
        return 'defender_attacker_loses_turn' if defender_type == 'ТР' else 'both'
    if defender_type == 'СМ' or attacker_type == 'СМ':
        return 'both'
    if attacker_type == 'Т':
        return 'both'
    if attacker_type == 'АБ' or defender_type == 'АБ':
        return 'special_explosion'
    return 'none'


def resolve_battle(attacker_type: str, defender_type: str) -> Dict[str, bool]:
    if attacker_type in ('СМ', 'ВМБ'):
        return {'attacker_destroyed': False, 'defender_destroyed': False, 'attacker_loses_turn': False}

    special_result = resolve_special_interaction(attacker_type, defender_type)

    if special_result == 'attacker':
        return {'attacker_destroyed': False, 'defender_destroyed': True, 'attacker_loses_turn': False}
    elif special_result == 'defender':
        return {'attacker_destroyed': True, 'defender_destroyed': False, 'attacker_loses_turn': False}
    elif special_result == 'both':
        return {'attacker_destroyed': True, 'defender_destroyed': True, 'attacker_loses_turn': False}
    elif special_result == 'attacker_mines_owner_loses_turn':
        return {'attacker_destroyed': False, 'defender_destroyed': True,
                'attacker_loses_turn': False, 'defender_loses_turn': True}
    elif special_result == 'defender_attacker_loses_turn':
        return {'attacker_destroyed': True, 'defender_destroyed': False, 'attacker_loses_turn': True}
    elif special_result == 'special_explosion':
        return {'attacker_destroyed': True, 'defender_destroyed': True,
                'special_explosion': True, 'attacker_loses_turn': False}

    attacker_strength = get_ship_strength(attacker_type)
    defender_strength = get_ship_strength(defender_type)

    if attacker_strength > defender_strength:
        return {'attacker_destroyed': False, 'defender_destroyed': True, 'attacker_loses_turn': False}
    elif defender_strength > attacker_strength:
        return {'attacker_destroyed': True, 'defender_destroyed': False, 'attacker_loses_turn': False}
    else:
        return {'attacker_destroyed': True, 'defender_destroyed': True, 'attacker_loses_turn': False}


def generate_battleship_field(player_zone: str = 'bottom') -> List[Dict[str, Any]]:
    field = [[0 for _ in range(COLS)] for _ in range(ROWS)]
    ships = []
    ship_id = 1

    min_y, max_y = (0, 4) if player_zone == 'top' else (10, 14)

    for ship_type in SHIP_TYPES_CONFIG:
        for _ in range(ship_type['count']):
            placed = False
            attempts = 0
            while not placed and attempts < 1000:
                x = random.randint(0, COLS - 1)
                y = random.randint(min_y, max_y)
                if field[y][x] == 0:
                    field[y][x] = ship_id
                    ships.append({
                        'id': ship_id, 'type': ship_type['code'],
                        'x': x, 'y': y, 'alive': True, 'placed': True
                    })
                    ship_id += 1
                    placed = True
                attempts += 1

    return ships


def ensure_61_ships(original_ships: List[Dict[str, Any]], player_zone: str = 'bottom') -> List[Dict[str, Any]]:
    valid_rows = set(range(0, 5)) if player_zone == 'top' else set(range(10, ROWS))
    
    logger.info(f"ensure_61_ships: zone={player_zone}, valid_rows={valid_rows}, ROWS={ROWS}")

    filtered = []
    seen_positions = set()
    for s in original_ships or []:
        x, y = s.get('x'), s.get('y')
        if isinstance(x, int) and isinstance(y, int) and 0 <= x < COLS and y in valid_rows:
            if (x, y) not in seen_positions:
                seen_positions.add((x, y))
                s2 = dict(s)
                s2['alive'] = s2.get('alive', True)
                s2['placed'] = True
                filtered.append(s2)

    type_to_ships: Dict[str, List[Dict[str, Any]]] = {}
    for s in filtered:
        type_to_ships.setdefault(s['type'], []).append(s)

    available_positions = [(x, y) for y in valid_rows for x in range(COLS) if (x, y) not in seen_positions]
    random.shuffle(available_positions)

    result = []
    next_id = 1
    for t in SHIP_TYPES_CONFIG:
        code, need = t['code'], t['count']
        have_list = type_to_ships.get(code, [])
        for s in have_list[:need]:
            s_out = {k: s[k] for k in ['type', 'x', 'y'] if k in s}
            s_out['id'] = next_id
            next_id += 1
            s_out['alive'] = True
            s_out['placed'] = True
            result.append(s_out)
        missing = need - len(have_list[:need])
        for _ in range(max(0, missing)):
            if not available_positions:
                break
            x, y = available_positions.pop()
            result.append({'id': next_id, 'type': code, 'x': x, 'y': y, 'alive': True, 'placed': True})
            next_id += 1

    while len(result) < 61:
        for t in SHIP_TYPES_CONFIG:
            code = t['code']
            count_now = sum(1 for s in result if s['type'] == code)
            if count_now < t['count']:
                if not available_positions:
                    used = {(s['x'], s['y']) for s in result}
                    available_positions = [(x, y) for y in valid_rows for x in range(COLS) if (x, y) not in used]
                    random.shuffle(available_positions)
                    if not available_positions:
                        break
                x, y = available_positions.pop()
                result.append({'id': next_id, 'type': code, 'x': x, 'y': y, 'alive': True, 'placed': True})
                next_id += 1
                break

    logger.info(f"ensure_61_ships result: {len(result)} ships, first few: {result[:3] if result else []}")
    return result[:61]


def get_ship_color(ship_type: str) -> Optional[str]:
    """Возвращает цвет корабля: 'green', 'blue', 'red', 'gray' или None для внесистемных."""
    return SHIP_COLORS.get(ship_type)


def can_ships_be_grouped(ship_types: List[str]) -> Tuple[bool, str]:
    """Проверяет, можно ли объединить указанные типы кораблей в группу.
    
    Правила:
    - Корабли серого цвета (КРПЛ) и индивидуальные типы нельзя объединять
    - Все корабли в группе должны быть одного цвета (зелёные/синие/красные)
    - Группа может состоять максимум из 3 кораблей
    """
    if not ship_types:
        return False, 'Не указаны типы кораблей'
    
    for ship_type in ship_types:
        if ship_type in INDIVIDUAL_TYPES:
            return False, f'Корабль типа {ship_type} не может быть объединен в группу'
        if ship_type not in GROUPABLE_TYPES:
            return False, f'Неизвестный тип корабля: {ship_type}'
    
    # Проверка: все корабли должны быть одного цвета
    colors = set()
    for ship_type in ship_types:
        color = get_ship_color(ship_type)
        colors.add(color)
    
    if len(colors) > 1:
        return False, f'Нельзя объединять корабли разных цветов в одну группу'
    
    if len(colors) == 1 and list(colors)[0] == 'gray':
        return False, f'Корабли серого цвета (КРПЛ) нельзя объединять в группы'

    # Ограничение по количеству
    if len(ship_types) > 3:
        return False, f'Группа может состоять максимум из 3 кораблей'

    return True, 'OK'


def are_ships_adjacent(ships: List[Dict[str, Any]]) -> bool:
    if len(ships) < 2:
        return True
    for i, ship1 in enumerate(ships):
        has_neighbor = False
        for j, ship2 in enumerate(ships):
            if i != j:
                distance = abs(ship1['x'] - ship2['x']) + abs(ship1['y'] - ship2['y'])
                if distance == 1:
                    has_neighbor = True
                    break
        if not has_neighbor:
            return False
    return True


def check_victory(battle_data: Dict[str, Any], game: Any) -> Optional[int]:
    """Проверяет условия победы. Возвращает user_id победителя или -1 при ничьей."""
    p1_id = game.player1_id
    p2_id = game.player2_id
    
    p1_ships = battle_data['positions'].get(str(p1_id), [])
    p2_ships = battle_data['positions'].get(str(p2_id), [])
    
    p1_vmb = [s for s in p1_ships if s.get('alive', True) and s.get('type') == 'ВМБ']
    p2_vmb = [s for s in p2_ships if s.get('alive', True) and s.get('type') == 'ВМБ']
    
    p1_movable = any(is_movable(s, battle_data, p1_id) for s in p1_ships if s.get('alive', True))
    p2_movable = any(is_movable(s, battle_data, p2_id) for s in p2_ships if s.get('alive', True))
    
    logger.info(f"Victory Check: P1({p1_id}) VMB={len(p1_vmb)} movable={p1_movable} | P2({p2_id}) VMB={len(p2_vmb)} movable={p2_movable}")

    p1_lost = len(p1_vmb) == 0 or not p1_movable
    p2_lost = len(p2_vmb) == 0 or not p2_movable
    
    if p1_lost and p2_lost:
        logger.info("Game Over: DRAW")
        return -1
    if p2_lost:
        logger.info(f"Game Over: P1({p1_id}) WINS")
        return p1_id
    if p1_lost:
        logger.info(f"Game Over: P2({p2_id}) WINS")
        return p2_id
        
    return None


def apply_ab_explosion(battle_data: Dict[str, Any], center_x: int, center_y: int) -> None:
    """Explode атомной бомбой (АБ) по правилам: квадрат 5x5 вокруг центра (радиус 2).

    В онлайне мы делаем это детерминированно и сразу. Детонация других АБ внутри зоны
    вызывается рекурсивно.
    """
    to_detonate = [(center_x, center_y)]
    detonated = set()

    while to_detonate:
        cx, cy = to_detonate.pop()
        if (cx, cy) in detonated:
            continue
        detonated.add((cx, cy))

        for player_id, ships in (battle_data.get('positions') or {}).items():
            for s in ships or []:
                if not s.get('alive', True):
                    continue
                sx, sy = s.get('x'), s.get('y')
                if not isinstance(sx, int) or not isinstance(sy, int):
                    continue
                if abs(sx - cx) <= 2 and abs(sy - cy) <= 2:
                    # Если внутри зоны есть другая АБ — она детонирует по тем же правилам
                    if s.get('type') == 'АБ' and (sx, sy) not in detonated:
                        to_detonate.append((sx, sy))
                    s['alive'] = False
                    s['revealed'] = True


def _get_group_ships(battle_data: Dict[str, Any], user_id: int, group_id: str) -> List[Dict[str, Any]]:
    ships = battle_data.get('positions', {}).get(str(user_id), []) or []
    return [s for s in ships if s.get('alive', True) and s.get('group_id') == group_id]


def _compute_group_strength(ships: List[Dict[str, Any]]) -> int:
    return sum(get_ship_strength(s.get('type', '')) for s in ships)


def _order_group_ships_for_poker(battle_data: Dict[str, Any], group_id: str, ships: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return ships in a deterministic order for 'poker' reveals.

    Prefer stored order in battle_data['groups'][group_id]['ships'] (list of ship ids).
    Fallback to sorting by id.
    """
    try:
        group = (battle_data.get('groups') or {}).get(group_id) or {}
        ordered_ids = group.get('ships') or []
        by_id = {s.get('id'): s for s in ships}
        ordered = [by_id.get(i) for i in ordered_ids if i in by_id]
        # Append any missing ships deterministically (compare by id, not by object)
        ordered_ids_set = set(i for i in ordered_ids if i in by_id)
        missing = [s for s in ships if s.get('id') not in ordered_ids_set]
        ordered.extend(sorted(missing, key=lambda s: int(s.get('id', 0))))
        return [s for s in ordered if s]
    except Exception:
        return sorted(ships, key=lambda s: int(s.get('id', 0)))


def _sort_ships_by_distance_to_ship(ships: List[Dict[str, Any]], reference_ship: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not reference_ship:
        return ships
    try:
        ref_x = int(reference_ship.get('x'))
        ref_y = int(reference_ship.get('y'))
    except Exception:
        return ships

    def sort_key(ship: Dict[str, Any]) -> Tuple[int, int]:
        try:
            x = int(ship.get('x'))
            y = int(ship.get('y'))
        except Exception:
            return (10**9, int(ship.get('id', 0)))
        return (abs(x - ref_x) + abs(y - ref_y), int(ship.get('id', 0)))

    return sorted(ships, key=sort_key)


def cleanup_dead_ships_from_groups(battle_data: Dict[str, Any], user_id: int) -> None:
    """Очищает мёртвых кораблей из групп пользователя. НЕ переформирует группы."""
    try:
        if not battle_data:
            return
        
        my_ships = battle_data.get('positions', {}).get(str(user_id), []) or []
        existing_groups = battle_data.get('groups', {}) or {}
        
        for gid in list(existing_groups.keys()):
            group = existing_groups[gid]
            group_creator = group.get('created_by')
            
            # Проверяем, что это НАША группа
            group_ships = group.get('ships') or []
            ships_in_our_positions = [sid for sid in group_ships if any(s.get('id') == sid for s in my_ships)]
            
            # Пропускаем группы других игроков
            if len(ships_in_our_positions) == 0:
                continue
            
            # Очищаем только мёртвых кораблей
            alive_ids = [sid for sid in group_ships if any(s.get('id') == sid and s.get('alive', True) for s in my_ships)]
            
            if not alive_ids:
                # Группа пуста - удаляем
                del existing_groups[gid]
                for s in my_ships:
                    if s.get('group_id') == gid:
                        del s['group_id']
            else:
                # Обновляем только живые корабли в группе
                group['ships'] = alive_ids
    except Exception as e:
        logger.warning(f'cleanup_dead_ships_from_groups error: {e}')


def _create_auto_group_for_ships(battle_data: Dict[str, Any], user_id: int, ship_objs: List[Dict[str, Any]]) -> Optional[str]:
    if not ship_objs or len(ship_objs) < 2:
        return None
    if 'groups' not in battle_data or battle_data.get('groups') is None:
        battle_data['groups'] = {}

    group_id = f"auto_{int(time.time())}_{random.randint(1000, 9999)}"
    ship_ids = [s.get('id') for s in ship_objs if s.get('id') is not None]
    total_strength = sum(get_ship_strength(s.get('type', '')) for s in ship_objs)

    for ship in ship_objs:
        ship['group_id'] = group_id

    battle_data['groups'][group_id] = {
        'id': group_id,
        'ships': ship_ids,
        'total_strength': total_strength,
        'leader_id': ship_ids[0] if ship_ids else None,
        'created_by': user_id,
        'ship_type': ship_objs[0].get('type', '') if ship_objs else '',
        'ship_count': len(ship_objs),
        'is_auto': True,
    }
    return group_id


def _find_best_auto_group_for_attacker(battle_data: Dict[str, Any], user_id: int, attacker: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not attacker or not attacker.get('alive', True) or attacker.get('type') not in GROUPABLE_TYPES:
        return []
    if attacker.get('group_id'):
        return []

    my_ships = battle_data.get('positions', {}).get(str(user_id), []) or []
    attacker_color = get_ship_color(attacker.get('type'))
    if attacker_color == 'gray':
        return []

    candidates = [
        s for s in my_ships
        if s.get('alive', True)
        and s.get('type') in GROUPABLE_TYPES
        and get_ship_color(s.get('type')) == attacker_color
        and s.get('id') != attacker.get('id')
        and not s.get('group_id')
    ]

    adjacent = [s for s in candidates if abs(s['x'] - attacker['x']) + abs(s['y'] - attacker['y']) == 1]
    if not adjacent:
        return []

    def is_linear_group(ships):
        if len(ships) < 3:
            return False
        xs = sorted(s['x'] for s in ships)
        ys = sorted(s['y'] for s in ships)
        x_span = xs[-1] - xs[0]
        y_span = ys[-1] - ys[0]
        return (x_span == 2 and y_span == 0) or (x_span == 0 and y_span == 2)

    # Соберем ВСЕ возможные тройки и отсортируем по приоритету
    all_triplets = []
    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            candidate = [attacker, candidates[i], candidates[j]]
            if are_ships_adjacent(candidate):
                is_linear = is_linear_group(candidate)
                strength = sum(get_ship_strength(s.get('type', '')) for s in candidate)
                # Приоритет: линейные > нелинейные
                priority = 2 if is_linear else 1
                all_triplets.append({
                    'group': candidate,
                    'strength': strength,
                    'priority': priority,
                    'is_linear': is_linear
                })
    
    # Сортируем по приоритету (линейные первыми), затем по силе
    all_triplets.sort(key=lambda x: (-x['priority'], -x['strength']))
    
    # Выбираем лучшую тройку
    if all_triplets:
        best_group = all_triplets[0]['group']
        logger.info(f"Auto-group selected: linear={all_triplets[0]['is_linear']}, strength={all_triplets[0]['strength']}")
        return best_group

    # Если не нашли тройку, ищем пару
    best_pair = []
    best_pair_strength = 0
    for ship in adjacent:
        candidate = [attacker, ship]
        if are_ships_adjacent(candidate):
            strength = sum(get_ship_strength(s.get('type', '')) for s in candidate)
            if strength > best_pair_strength:
                best_pair = candidate
                best_pair_strength = strength

    return best_pair if len(best_pair) >= 2 else []


def recompute_auto_groups_for_user(battle_data: Dict[str, Any], user_id: int) -> bool:
    """Переформирует группы текущего пользователя: очищает автоматические, сохраняет ручные."""
    changed = False
    try:
        if not battle_data:
            return False

        if 'groups' not in battle_data or battle_data.get('groups') is None:
            battle_data['groups'] = {}
        my_ships = battle_data.get('positions', {}).get(str(user_id), []) or []
        existing_groups = battle_data['groups']

        # Удаляем stale group_id, если группа уже удалена из данных
        known_group_ids = set(existing_groups.keys())
        for ship in my_ships:
            if ship.get('group_id') and ship['group_id'] not in known_group_ids:
                del ship['group_id']
                changed = True

        logger.info(f'recompute_auto_groups_for_user: user_id={user_id}, groups_count={len(existing_groups)}, ships_count={len(my_ships)}')

        # ШАГ 1: Полностью удаляем ВСЕ автоматические группы (is_auto == True)
        # Это гарантирует, что после хода группы будут полностью перестроены
        # из текущих позиций кораблей.
        # Ручные группы (без is_auto или is_auto == False) сохраняются нетронутыми.
        auto_groups_to_remove = []
        for gid, group in list(existing_groups.items()):
            # Удаляем только auto-группы (помечены is_auto=True)
            if not group.get('is_auto', False):
                continue  # это ручная группа, не трогаем
            
            # Проверяем, есть ли корабли этой группы у данного игрока
            group_ships = group.get('ships') or []
            ships_in_our_positions = [sid for sid in group_ships if any(s.get('id') == sid for s in my_ships)]
            if len(ships_in_our_positions) == 0:
                continue  # группа другого игрока
            
            auto_groups_to_remove.append(gid)
        
        for gid in auto_groups_to_remove:
            logger.info(f'Removing auto group {gid} for full recompute')
            del existing_groups[gid]
            for s in my_ships:
                if s.get('group_id') == gid:
                    del s['group_id']
                    changed = True

        # ШАГ 2: Очищаем мёртвые корабли из ручных групп
        for gid in list(existing_groups.keys()):
            group = existing_groups[gid]
            group_ships = group.get('ships') or []
            ships_in_our_positions = [sid for sid in group_ships if any(s.get('id') == sid for s in my_ships)]

            if len(ships_in_our_positions) == 0:
                continue

            alive_ids = [sid for sid in group_ships if any(s.get('id') == sid and s.get('alive', True) for s in my_ships)]
            if alive_ids != group_ships:
                changed = True
            if not alive_ids:
                del existing_groups[gid]
                for s in my_ships:
                    if s.get('group_id') == gid:
                        del s['group_id']
                        changed = True
            else:
                group['ships'] = alive_ids

        # ШАГ 3: Создаём новые автоматические группы из кораблей без group_id
        eligible = [
            s for s in my_ships
            if s.get('alive', True) and not s.get('group_id') and s.get('type') in GROUPABLE_TYPES
        ]
        if not eligible:
            return changed

        color_groups = {}
        for ship in eligible:
            color = get_ship_color(ship.get('type'))
            if color not in color_groups:
                color_groups[color] = []
            color_groups[color].append(ship)

        new_groups = []
        used = set()

        for color, ships in color_groups.items():
            if color == 'gray' or len(ships) < 2:
                continue
            ships.sort(key=lambda s: (s['y'], s['x']))

            # Сначала соберем ВСЕ возможные тройки и отсортируем по приоритету
            all_triplets = []
            for i in range(len(ships)):
                for j in range(i + 1, len(ships)):
                    for k in range(j + 1, len(ships)):
                        trio = [ships[i], ships[j], ships[k]]
                        if are_ships_adjacent(trio):
                            # Определяем тип группы
                            xs = sorted(s['x'] for s in trio)
                            ys = sorted(s['y'] for s in trio)
                            x_span = xs[-1] - xs[0]
                            y_span = ys[-1] - ys[0]
                            is_linear = (x_span == 2 and y_span == 0) or (x_span == 0 and y_span == 2)
                            is_l_shape = x_span == 1 and y_span == 1
                            
                            # Приоритет: линейные > L-образные
                            priority = 2 if is_linear else (1 if is_l_shape else 0)
                            all_triplets.append({
                                'ships': trio,
                                'priority': priority,
                                'is_linear': is_linear
                            })
            
            # Сортируем по приоритету (линейные первыми)
            all_triplets.sort(key=lambda x: (-x['priority']))
            
            # Создаем группы по приоритету
            for triplet in all_triplets:
                ship_ids = [s['id'] for s in triplet['ships']]
                if all(sid not in used for sid in ship_ids):
                    new_groups.append(ship_ids)
                    used.update(ship_ids)
                    logger.info(f"Auto-created group: linear={triplet['is_linear']}, ships={ship_ids}")

            remaining = [s for s in ships if s.get('id') not in used]
            for i in range(len(remaining)):
                if remaining[i].get('id') in used:
                    continue
                for j in range(i + 1, len(remaining)):
                    if remaining[j].get('id') in used:
                        continue
                    if abs(remaining[i]['x'] - remaining[j]['x']) + abs(remaining[i]['y'] - remaining[j]['y']) == 1:
                        new_groups.append([remaining[i]['id'], remaining[j]['id']])
                        used.update([remaining[i]['id'], remaining[j]['id']])
                        break

        if not new_groups:
            return changed

        for ship_ids in new_groups:
            gid = f"auto_{int(time.time())}_{random.randint(1000, 9999)}"
            ships_objs = [s for s in eligible if s.get('id') in ship_ids]
            total = sum(get_ship_strength(s.get('type')) for s in ships_objs)
            for s in ships_objs:
                s['group_id'] = gid
            existing_groups[gid] = {
                'id': gid,
                'ships': ship_ids,
                'total_strength': total,
                'leader_id': ship_ids[0],
                'created_by': user_id,
                'ship_type': ships_objs[0].get('type') if ships_objs else '',
                'ship_count': len(ships_objs),
                'is_auto': True,
            }
            changed = True
    except Exception as e:
        logger.warning(f'recompute_auto_groups_for_user error: {e}')
    return changed



def resolve_poker_group_battle(
    attacker_ships: List[Dict[str, Any]],
    defender_ships: List[Dict[str, Any]],
    battle_data: Dict[str, Any],
    attacker_group_id: Optional[str] = None,
    defender_group_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve group vs group (or group vs single) battle using 'poker' incremental reveal.

    Mechanics implemented:
    - Start with 1 revealed ship from attacker.
    - Defender reveals ships until its revealed strength >= attacker strength or exhausted.
    - If defender strength > attacker strength, attacker reveals until >= or exhausted.
    - Repeat until decision.
    - If equal strengths and both cannot reveal more => both sides destroyed.
    """
    a_ordered = attacker_ships
    d_ordered = defender_ships
    if attacker_group_id:
        a_ordered = _order_group_ships_for_poker(battle_data, attacker_group_id, attacker_ships)
    if defender_group_id:
        d_ordered = _order_group_ships_for_poker(battle_data, defender_group_id, defender_ships)

    a_revealed_n = min(1, len(a_ordered))
    d_revealed_n = 0

    # Defender responds first
    while True:
        a_strength = _poker_strength(a_ordered, a_revealed_n)

        while d_revealed_n < len(d_ordered) and _poker_strength(d_ordered, d_revealed_n) < a_strength:
            d_revealed_n += 1

        d_strength = _poker_strength(d_ordered, d_revealed_n)

        if d_strength > a_strength:
            # Attacker must respond
            while a_revealed_n < len(a_ordered) and _poker_strength(a_ordered, a_revealed_n) < d_strength:
                a_revealed_n += 1
            a_strength = _poker_strength(a_ordered, a_revealed_n)
            if a_strength > d_strength:
                continue
            if a_strength == d_strength:
                # If attacker can't improve further and defender can't improve further => tie
                if a_revealed_n == len(a_ordered) and d_revealed_n == len(d_ordered):
                    break
                # Otherwise allow defender to reveal again
                continue
            # Attacker couldn't catch up
            break

        if d_strength < a_strength:
            # Defender couldn't catch up
            break

        # Equal strengths
        if a_revealed_n == len(a_ordered) and d_revealed_n == len(d_ordered):
            break
        # Defender can still reveal to try to exceed
        if d_revealed_n < len(d_ordered):
            d_revealed_n += 1
            continue
        # Defender exhausted, attacker can try to exceed
        if a_revealed_n < len(a_ordered):
            a_revealed_n += 1
            continue
        break

    a_strength = _poker_strength(a_ordered, a_revealed_n)
    d_strength = _poker_strength(d_ordered, d_revealed_n)

    attacker_destroyed = False
    defender_destroyed = False
    if a_strength > d_strength:
        defender_destroyed = True
    elif d_strength > a_strength:
        attacker_destroyed = True
    else:
        attacker_destroyed = True
        defender_destroyed = True

    # Reveal only ships that were revealed during the poker sequence
    for s in a_ordered[:a_revealed_n]:
        s['revealed'] = True
    for s in d_ordered[:d_revealed_n]:
        s['revealed'] = True

    return {
        'attacker_destroyed': attacker_destroyed,
        'defender_destroyed': defender_destroyed,
        'attacker_revealed_n': a_revealed_n,
        'defender_revealed_n': d_revealed_n,
        'attacker_strength': a_strength,
        'defender_strength': d_strength,
        'defender_loses_turn': False,
    }


def _poker_strength(ships: List[Dict[str, Any]], revealed_n: int) -> int:
    """Возвращает ранг в групповой таблице для первых revealed_n кораблей по позиции."""
    if not ships or revealed_n <= 0:
        return 0
    # Берём первые revealed_n кораблей по позиции (не фильтруем по revealed=True)
    visible = ships[:max(0, revealed_n)]
    types = tuple(sorted(s.get('type', '') for s in visible))
    rank = GROUP_RANK.get(types)
    if rank is not None:
        return rank
    # Фолбэк: если комбинация не в таблице, используем сумму сил
    raw = sum(SHIP_STRENGTH_MAP.get(s.get('type', ''), 0) for s in visible)
    return min(raw, 9)


def _ensure_pending_reveals_marked(ships: List[Dict[str, Any]], revealed_n: int) -> None:
    for s in (ships or [])[:max(0, revealed_n)]:
        s['revealed'] = True


def _get_actually_revealed_ships(ships: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Возвращает корабли, которые реально раскрыты (revealed=True), в порядке их раскрытия."""
    return [s for s in (ships or []) if s.get('revealed', False)]


def _reveal_pending_combat_ships_in_order(pending: Dict[str, Any], battle_data: Dict[str, Any], role: str, count: int = 1, selected_ids: Optional[List[Any]] = None) -> List[int]:
    """Reveal the next N pending combat ships for the given role in pending order.
    
    If selected_ids is provided (branching mode), those specific ships are revealed
    regardless of their position in the ordered list. Used for T-shape branching when
    defender picks which 2 of 3 hidden chips to form their group.
    """
    if role == 'attacker':
        player_id = pending.get('attacker_player_id')
        ship_ids = pending.get('attacker_ship_ids') or []
        revealed_key = 'attacker_revealed_ids'
        revealed_n_key = 'attacker_revealed_n'
    else:
        player_id = pending.get('defender_player_id')
        ship_ids = pending.get('defender_ship_ids') or []
        revealed_key = 'defender_revealed_ids'
        revealed_n_key = 'defender_revealed_n'

    if revealed_key not in pending:
        pending[revealed_key] = []

    already_revealed = set(pending.get(revealed_key) or [])

    # Branching mode: reveal specific selected ships instead of first N in order
    if selected_ids:
        # Reorder ship_ids so selected ones come first among the unrevealed
        # (after already-revealed ones at the beginning)
        already_revealed_list = [sid for sid in ship_ids if sid in already_revealed]
        selected_valid = [sid for sid in selected_ids if sid in ship_ids and sid not in already_revealed]
        remaining = [sid for sid in ship_ids if sid not in already_revealed and sid not in selected_valid]

        # Reorder ship_ids: already_revealed + newly_selected + rest
        if role == 'attacker':
            pending['attacker_ship_ids'] = already_revealed_list + selected_valid + remaining
        else:
            pending['defender_ship_ids'] = already_revealed_list + selected_valid + remaining

        new_ids = selected_valid
        pending[revealed_key].extend(new_ids)
        pending[revealed_n_key] = len(pending[revealed_key])

        # Mark selected branching as chosen
        if role == 'attacker':
            pending['attacker_branching_selected_ids'] = list(set(pending.get('attacker_branching_selected_ids') or []) | set(new_ids))
        else:
            pending['branching_selected_ids'] = list(set(pending.get('branching_selected_ids') or []) | set(new_ids))

        ships = battle_data.get('positions', {}).get(str(player_id), []) or []
        for ship in ships:
            if ship.get('id') in new_ids:
                ship['revealed'] = True
        return new_ids

    remaining = [sid for sid in ship_ids if sid not in already_revealed]
    if not remaining:
        return []

    reveal_count = min(max(1, count), len(remaining))
    new_ids = remaining[:reveal_count]
    pending[revealed_key].extend(new_ids)
    pending[revealed_n_key] = len(pending[revealed_key])

    ships = battle_data.get('positions', {}).get(str(player_id), []) or []
    for ship in ships:
        if ship.get('id') in new_ids:
            ship['revealed'] = True

    return new_ids


def _get_pending_combat_ships(pending: Dict[str, Any], battle_data: Dict[str, Any], role: str) -> List[Dict[str, Any]]:
    player_id = pending.get('attacker_player_id') if role == 'attacker' else pending.get('defender_player_id')
    ship_ids = (pending.get('attacker_ship_ids') or []) if role == 'attacker' else (pending.get('defender_ship_ids') or [])
    ships = battle_data.get('positions', {}).get(str(player_id), []) or []
    ship_by_id = {str(ship.get('id')): ship for ship in ships if ship.get('alive', True)}
    return [ship_by_id[str(sid)] for sid in ship_ids if str(sid) in ship_by_id]


def _is_adjacent(ship_a: Dict[str, Any], ship_b: Dict[str, Any]) -> bool:
    return ship_a is not None and ship_b is not None and abs(int(ship_a.get('x', 0)) - int(ship_b.get('x', 0))) + abs(int(ship_a.get('y', 0)) - int(ship_b.get('y', 0))) == 1


def _validate_pending_combat_reveal_selection(pending: Dict[str, Any], battle_data: Dict[str, Any], role: str, selected_ship_ids: List[Any]) -> bool:
    """Validates that selected ships for reveal are adjacent to already-revealed ships or attacking ship.
    
    Rules:
    1. If no ships selected yet (empty list), return True (valid)
    2. Selected ships must be unrevealed (from the same role's group)
    3. Selected ships must be adjacent to:
       - For defender: any revealed ship in their group, OR the attacking ship from attacker's group
       - For attacker: any revealed ship in their group, OR the defending ship(s) from defender's group
    4. If multiple ships selected, they must form a connected path through revealed/selected ships
    5. Branching constraint: In T-shape scenarios where multiple groups can be formed, 
       limit selection to prevent choosing all branching options (max 2 additional pieces)
    """
    if not selected_ship_ids:
        return True

    my_ships = _get_pending_combat_ships(pending, battle_data, role)
    hidden_ships = [ship for ship in my_ships if not ship.get('revealed', False)]
    hidden_by_id = {str(ship.get('id')): ship for ship in hidden_ships}
    selected_ships = [hidden_by_id.get(str(sid)) for sid in selected_ship_ids]
    
    # All selected ships must exist and be unrevealed
    if len(selected_ships) != len(selected_ship_ids) or any(ship is None for ship in selected_ships):
        return False

    # Branching constraint: If there are multiple hidden ships in the group (branching scenario),
    # limit selection to prevent choosing all options. This forces strategic group choice.
    # Get ships that are already revealed in our group
    revealed_in_my_group = [ship for ship in my_ships if ship.get('revealed', False)]
    
    # Get opponent's revealed ships
    opponent_role = 'defender' if role == 'attacker' else 'attacker'
    opponent_ships = _get_pending_combat_ships(pending, battle_data, opponent_role)
    revealed_in_opponent_group = [ship for ship in opponent_ships if ship.get('revealed', False)]
    
    # All revealed ships (ours + opponent's) that we can be adjacent to
    all_revealed_ships = revealed_in_my_group + revealed_in_opponent_group
    
    if not all_revealed_ships:
        # No ships revealed yet at all - can't select anything
        return False

    # Selection limit: Can select max 2 additional ships (1 already revealed by CD)
    # Total revealed ships in group cannot exceed 3
    revealed_count = len(revealed_in_my_group)
    if revealed_count + len(selected_ships) > 3:
        return False

    # Check if selected ships are adjacent to revealed ships
    adjacent_to_revealed = [any(_is_adjacent(ship, revealed) for revealed in all_revealed_ships) for ship in selected_ships]
    
    if len(selected_ships) == 1:
        # Single ship must be adjacent to at least one revealed ship
        return adjacent_to_revealed[0]

    # Multiple ships selected
    if all(adjacent_to_revealed):
        # All selected ships are adjacent to revealed - valid
        return True

    if not any(adjacent_to_revealed):
        # None adjacent to revealed - check if they form a chain
        return False

    # Some adjacent to revealed, some not - check if they form a connected path
    # through each other and revealed ships
    return all(any(_is_adjacent(ship, other) or any(_is_adjacent(ship, r) for r in all_revealed_ships) 
                   for other in selected_ships if other is not ship) 
               for ship in selected_ships)


def _resolve_delayed_finish_if_ready(battle_data: Dict[str, Any], game: Game, battle: BattleState) -> Optional[Dict[str, Any]]:
    pending = battle_data.get('pending_combat') or {}
    if not pending:
        return None

    now = int(time.time())

    # ГАРАНТИРОВАННЫЙ TIMEOUT: если бой (покер) длится дольше 5 минут,
    # принудительно завершаем его по текущим раскрытым силам.
    # Это предотвращает бесконечное зависание групповой атаки,
    # если один из игроков не отвечает.
    started_at = int(pending.get('started_at') or 0)
    if started_at and now - started_at > 300:
        logger.warning(f'Pending combat timeout (5 min) for game {game.id}, force resolving')
        return _resolve_pending_combat(battle_data, game, battle)

    if not pending.get('finish_requested_at'):
        return None

    finish_requested_at = int(pending.get('finish_requested_at') or 0)
    finish_delay = int(pending.get('finish_delay_seconds') or 2)
    if now < finish_requested_at + finish_delay:
        return None

    initiator_id = pending.get('finish_initiator_id')
    battle_info = _resolve_pending_combat(battle_data, game, battle)

    if battle.status != 'finished' and game.status != 'finished':
        opponent_id = get_opponent_id(game, initiator_id or pending.get('attacker_player_id'))
        if opponent_id:
            battle.current_turn_player_id = opponent_id
            battle.move_start_time = int(time.time())
            battle.status = 'TURN_P2' if battle.current_turn_player_id == game.player2_id else 'TURN_P1'
            battle_data['move_timer'] = 30
            timer = GameTimer.get_or_none(GameTimer.game_id == game.id)
            if timer:
                timer.current_turn_player_id = battle.current_turn_player_id
                timer.current_turn_start_time = battle.move_start_time
                timer.save()

    battle.positions = json.dumps(battle_data)
    battle.save()
    return battle_info


def _resolve_pending_combat(battle_data: Dict[str, Any], game: Game, battle: BattleState) -> Dict[str, Any]:
    pending = battle_data.get('pending_combat') or {}
    attacker_player_id = pending.get('attacker_player_id')
    defender_player_id = pending.get('defender_player_id')
    attacker_ship_ids = pending.get('attacker_ship_ids') or []
    defender_ship_ids = pending.get('defender_ship_ids') or []
    a_revealed_n = int(pending.get('attacker_revealed_n') or 0)
    d_revealed_n = int(pending.get('defender_revealed_n') or 0)

    a_ships_all = battle_data.get('positions', {}).get(str(attacker_player_id), []) or []
    d_ships_all = battle_data.get('positions', {}).get(str(defender_player_id), []) or []

    a_by_id = {s.get('id'): s for s in a_ships_all if s.get('alive', True)}
    d_by_id = {s.get('id'): s for s in d_ships_all if s.get('alive', True)}

    a_ordered = [a_by_id.get(i) for i in attacker_ship_ids if i in a_by_id]
    d_ordered = [d_by_id.get(i) for i in defender_ship_ids if i in d_by_id]
    a_ordered = [s for s in a_ordered if s]
    d_ordered = [s for s in d_ordered if s]

    a_strength = _poker_strength(a_ordered, a_revealed_n)
    d_strength = _poker_strength(d_ordered, d_revealed_n)

    attacker_destroyed = False
    defender_destroyed = False
    if a_strength > d_strength:
        defender_destroyed = True
    elif d_strength > a_strength:
        attacker_destroyed = True
    else:
        # При равных силах — взаимное уничтожение раскрытых кораблей
        attacker_destroyed = True
        defender_destroyed = True

    # При завершении боя уничтожаем только РАСКРЫТЫЕ корабли проигравшей стороны (или обеих при равных)
    # Определяем какие корабли реально раскрыты (по revealed=True), а не по позиции
    a_revealed_ships = [s for s in a_ordered if s.get('revealed', False)]
    d_revealed_ships = [s for s in d_ordered if s.get('revealed', False)]
    if attacker_destroyed:
        for s in a_revealed_ships:
            s['alive'] = False
            s['revealed'] = True
    if defender_destroyed:
        for s in d_revealed_ships:
            s['alive'] = False
            s['revealed'] = True

    # HIDE surviving ships that were revealed during combat
    # Dead ships remain revealed, but survivors are hidden again
    for s in a_ordered:
        if s.get('alive', True) and s.get('revealed', False):
            s['revealed'] = False
    for s in d_ordered:
        if s.get('alive', True) and s.get('revealed', False):
            s['revealed'] = False

    # Clear pending combat
    battle_data.pop('pending_combat', None)

    winner_id = check_victory(battle_data, game)
    if winner_id is not None:
        battle.status = 'finished'
        game.status = 'finished'
        game.save()
        battle_data['status'] = 'finished'
        battle_data['winner_id'] = winner_id
        battle.positions = json.dumps(battle_data)
        battle.save()

    return {
        'attacker_destroyed': attacker_destroyed,
        'defender_destroyed': defender_destroyed,
        'attacker_strength': a_strength,
        'defender_strength': d_strength,
        'attacker_ship_ids': attacker_ship_ids,
        'defender_ship_ids': defender_ship_ids,
        'attacker_revealed_n': pending.get('attacker_revealed_n', 0),
        'defender_revealed_n': pending.get('defender_revealed_n', 0),
    }


def _advance_poker_turn(pending: Dict[str, Any], battle_data: Dict[str, Any]) -> None:
    """Advance which side should act next. After each reveal, turn passes to the other side."""
    current_actor = pending.get('next_actor') or 'attacker'
    # Просто чередуем: если был атакующий, теперь защитник, и наоборот
    pending['next_actor'] = 'defender' if current_actor == 'attacker' else 'attacker'


def get_opponent_id(game: Game, user_id: int) -> Optional[int]:
    if game.player1_id == user_id:
        return game.player2_id
    elif game.player2_id == user_id:
        return game.player1_id
    return None


def get_player1_id(game: Game) -> Optional[int]:
    return game.player1_id


def update_user_activity(user_id: int, nickname: str) -> None:
    (OnlineUser.insert(user_id=user_id, nickname=nickname, last_activity=datetime.now(), is_searching=0)
     .on_conflict(
         conflict_target=[OnlineUser.user],
         update={OnlineUser.last_activity: datetime.now(), OnlineUser.nickname: nickname}
     ).execute())


def set_user_searching(user_id: int, nickname: str, is_searching: int) -> None:
    (OnlineUser.insert(user_id=user_id, nickname=nickname, last_activity=datetime.now(), is_searching=is_searching)
     .on_conflict(
         conflict_target=[OnlineUser.user],
         update={OnlineUser.last_activity: datetime.now(), OnlineUser.is_searching: is_searching,
                 OnlineUser.nickname: nickname}
     ).execute())


def get_online_users() -> List[OnlineUser]:
    return list(OnlineUser.select().where(
        OnlineUser.last_activity > datetime.now().timestamp() - 90
    ).order_by(OnlineUser.last_activity.desc()))


def get_searching_users() -> List[OnlineUser]:
    return list(OnlineUser.select().where(
        (OnlineUser.is_searching == 1) &
        (OnlineUser.last_activity > datetime.now().timestamp() - 30)
    ).order_by(OnlineUser.last_activity))


def cleanup_offline_users() -> None:
    deleted = OnlineUser.delete().where(
        OnlineUser.last_activity <= datetime.now().timestamp() - 90
    ).execute()
    if deleted > 0:
        logger.info(f'🧹 Очищено {deleted} offline пользователей')

    Queue.delete().where(Queue.timestamp <= datetime.now().timestamp() - 60).execute()
    PlayerSearch.delete().where(PlayerSearch.created_at <= datetime.now().timestamp() - 600).execute()


def cleanup_stale_games() -> int:
    """Удаляет брошенные игры (waiting older than 15min, active setup > 30min no progress).
    Returns count of cleaned games."""
    now = int(time.time())
    cleaned = 0

    # 1. Удаляем игры-ожидания старше 15 минут где так и не зашёл второй игрок
    stale_waiting = Game.select().where(
        (Game.status == 'waiting') &
        (Game.player2_id.is_null()) &
        (Game.created_at <= datetime.now().timestamp() - 900)  # 15 минут
    )
    for g in stale_waiting:
        _delete_game_cascade(g.id)
        cleaned += 1
        logger.info(f'🧹 Удалена брошенная waiting-игра {g.id} (invite: {g.invite_code})')

    # 2. Удаляем активные игры где setup длится > 20 минут без завершения
    active_setup_games = Game.select().where(
        (Game.status == 'active') &
        (Game.player2_id.is_not_null())
    )
    for g in active_setup_games:
        timer = GameTimer.get_or_none(GameTimer.game_id == g.id)
        if timer and timer.game_phase == 'setup':
            elapsed = now - timer.setup_start_time
            if elapsed > 1200:  # 20 минут на setup
                # Проверяем, сделал ли кто-то готовность
                p1_setup = SetupStatus.get_or_none(game_id=g.id, user_id=g.player1_id)
                p2_setup = SetupStatus.get_or_none(game_id=g.id, user_id=g.player2_id)
                if not (p1_setup and p1_setup.done) and not (p2_setup and p2_setup.done):
                    # Никто не завершил setup за 20 минут — удаляем
                    _delete_game_cascade(g.id)
                    cleaned += 1
                    logger.info(f'🧹 Удалена зависшая setup-игра {g.id}')

    # 3. Удаляем пустые игры (оба игрока null - служебный мусор)
    empty_games = Game.select().where(Game.player1_id.is_null() & Game.player2_id.is_null())
    for g in empty_games:
        _delete_game_cascade(g.id)
        cleaned += 1
        logger.info(f'🧹 Удалена пустая игра {g.id}')

    return cleaned


def _delete_game_cascade(game_id: int) -> None:
    """Безопасное удаление игры и всех связанных записей."""
    try:
        GameTimer.delete().where(GameTimer.game_id == game_id).execute()
        GamePause.delete().where(GamePause.game_id == game_id).execute()
        SetupStatus.delete().where(SetupStatus.game_id == game_id).execute()
        PlayerShips.delete().where(PlayerShips.game_id == game_id).execute()
        BattleState.delete().where(BattleState.game_id == game_id).execute()
        ChatMessage.delete().where(ChatMessage.game_id == game_id).execute()
        GameInvite.delete().where(GameInvite.game_id == game_id).execute()
        Game.delete().where(Game.id == game_id).execute()
    except Exception as e:
        logger.warning(f'Error during cascade delete for game {game_id}: {e}')


def init_game_timer(game_id: int, player1_id: int, player2_id: Optional[int]) -> None:
    current_time = int(time.time())
    GameTimer.insert(
        game_id=game_id,
        setup_start_time=current_time,
        total_time_p1=900,
        total_time_p2=900,
        current_turn_start_time=current_time,
        current_turn_player_id=player1_id,
        game_phase='setup'
    ).execute()
    logger.info(f'Таймер инициализирован для игры {game_id}')


def init_battle_state(game_id: int, player1_id: int, player2_id: int) -> bool:
    logger.info(f'Инициализация боя для игры {game_id}: p1={player1_id}, p2={player2_id}')

    p1_ships = PlayerShips.get_or_none(game_id=game_id, user_id=player1_id)
    p2_ships = PlayerShips.get_or_none(game_id=game_id, user_id=player2_id)

    if not p1_ships or not p2_ships:
        ships1 = generate_battleship_field('top')
        ships2 = generate_battleship_field('bottom')
        PlayerShips.replace(game_id=game_id, user_id=player1_id, ships=json.dumps(ships1)).execute()
        PlayerShips.replace(game_id=game_id, user_id=player2_id, ships=json.dumps(ships2)).execute()
    else:
        # ensure_61_ships гарантирует ровно 61 фишку у каждого игрока в своей зоне.
        # Если по какой-то причине у игрока пустой/неполный PlayerShips (например,
        # нажал "Готов" без сохранения), добиваем расстановку автоматически, чтобы
        # у ОБОИХ игроков бой стартовал с полным флотом и никто не завис в загрузке.
        ships1 = ensure_61_ships(json.loads(p1_ships.ships), 'top')
        ships2 = ensure_61_ships(json.loads(p2_ships.ships), 'bottom')
        # Сохраняем добитую расстановку обратно (для консистентности с боем)
        PlayerShips.replace(game_id=game_id, user_id=player1_id, ships=json.dumps(ships1)).execute()
        PlayerShips.replace(game_id=game_id, user_id=player2_id, ships=json.dumps(ships2)).execute()

    battle_ships1 = [{
        'id': i, 'type': s['type'], 'x': s['x'], 'y': s['y'],
        'alive': True, 'revealed': False, 'size': s.get('size', 1)
    } for i, s in enumerate(ships1)]
    battle_ships2 = [{
        'id': i, 'type': s['type'], 'x': s['x'], 'y': s['y'],
        'alive': True, 'revealed': False, 'size': s.get('size', 1)
    } for i, s in enumerate(ships2)]

    positions = {str(player1_id): battle_ships1, str(player2_id): battle_ships2}
    current_turn = player1_id
    now = int(time.time())
    total_time = 15 * 60

    battle_data = {
        'positions': positions,
        'current_turn': current_turn,
        'move_start_time': now,
        'total_time_p1': total_time,
        'total_time_p2': total_time,
        'status': 'TURN_P1',
        'pauses_p1': {'long': 1, 'short': 1},
        'pauses_p2': {'long': 1, 'short': 1},
        'killed_ships_p1': {},
        'killed_ships_p2': {},
        'move_timer': 30,
        'turn_move_points': 0,
        'turn_actor_id': None,
        # ОБЩИЙ ТАЙМЕР МАТЧА (15 минут): источник истины на сервере.
        # match_started_at — момент старта боя, accumulated_pause_time —
        # суммарное время в паузах (матчевый таймер замирает во время паузы).
        'match_started_at': now,
        'accumulated_pause_time': 0
    }

    BattleState.replace(
        game_id=game_id,
        positions=json.dumps(battle_data),
        current_turn_player_id=current_turn,
        move_start_time=now,
        total_time_p1=total_time,
        total_time_p2=total_time,
        status='TURN_P1'
    ).execute()

    GameTimer.update(
        total_time_p1=total_time,
        total_time_p2=total_time,
        current_turn_start_time=now,
        current_turn_player_id=current_turn,
        game_phase='battle'
    ).where(GameTimer.game_id == game_id).execute()

    logger.info(f'Бой успешно инициализирован для игры {game_id}')
    return True


# =============================================================================
# MONKEY-PATCH: автоматическое WebSocket-вещание при каждом сохранении битвы
# =============================================================================

_original_battle_save = BattleState.save

def _battle_save_with_emit(self: BattleState, *args: Any, **kwargs: Any) -> Any:
    result = _original_battle_save(self, *args, **kwargs)
    try:
        if self.game_id and self.positions:
            battle_data = json.loads(self.positions)
            emit_game_state(self.game_id, battle_data)
    except Exception as e:
        logger.warning(f'WebSocket emit failed on save: {e}')
    return result


BattleState.save = _battle_save_with_emit

# =============================================================================
# ПРОВЕРКА ТАЙМЕРОВ (исправлена)
# =============================================================================

def _accumulate_pause_time(game_id: int, seconds: int) -> None:
    """Добавляет фактически прошедшее время паузы в battle_data['accumulated_pause_time'].
    Используется для общего матчевого таймера (15 минут), который замирает во время паузы."""
    try:
        battle = BattleState.get_or_none(BattleState.game_id == game_id)
        if not battle:
            return
        battle_data = json.loads(battle.positions)
        current = int(battle_data.get('accumulated_pause_time') or 0)
        battle_data['accumulated_pause_time'] = current + int(seconds)
        battle.positions = json.dumps(battle_data)
        battle.save()
    except Exception as e:
        logger.warning(f'accumulate_pause_time error: {e}')


def _compute_match_remaining(battle_data: Dict[str, Any], now: int) -> int:
    """Считает оставшееся время общего матчевого таймера (900 сек = 15:00).
    Источник истины на сервере. Таймер замирает во время паузы
    (время пауз накапливается в accumulated_pause_time)."""
    match_started = int(battle_data.get('match_started_at') or now)
    accumulated_pause = int(battle_data.get('accumulated_pause_time') or 0)
    remaining = 900 - (now - match_started - accumulated_pause)
    return max(0, remaining)


def check_game_timers(game_id: int, user_id: int) -> Tuple[bool, Optional[Dict]]:
    """
    Проверяет таймеры игры. Если время истекло, применяет штраф (отнимает 1 секунду)
    и при необходимости завершает игру.
    Возвращает (ok, response) – если ok=False, нужно вернуть response клиенту.
    """
    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return False, {'ok': False, 'error': 'Игра не найдена'}

    timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
    if not timer:
        # Таймер отсутствует – создаём его (на случай, если игра была создана без таймера)
        logger.warning(f'Таймер не найден для игры {game_id}, создаём автоматически')
        init_game_timer(game_id, game.player1_id, game.player2_id)
        timer = GameTimer.get_or_none(GameTimer.game_id == game_id)

    now = int(time.time())

    # Автозавершение паузы, если её длительность (1/3 минуты) истекла.
    # Выбранное значение паузы (short=60с, long=180с) реально применяется.
    active_pause = GamePause.select().where(
        (GamePause.game_id == game_id) & (GamePause.is_active == 1)
    ).first()
    if active_pause:
        elapsed = now - active_pause.pause_start_time
        if elapsed >= active_pause.pause_duration:
            logger.info(f'Пауза автоматически завершена (длительность {active_pause.pause_duration}с истекла) для игры {game_id}')
            GamePause.update(is_active=0).where(GamePause.id == active_pause.id).execute()
            _accumulate_pause_time(game_id, active_pause.pause_duration)
            # После окончания паузы продолжаем обычную обработку таймеров
        else:
            return True, None

    # ЖЁСТКАЯ СИНХРОНИЗАЦИЯ ФАЗЫ:
    # Если бой уже начат (BattleState существует), но таймер почему-то остался
    # в фазе 'setup' (из-за гонки инициализации боя), принудительно переключаем
    # на 'battle'. Иначе check_game_timers НЕ передаёт ход по таймауту 30с (фаза
    # setup обрабатывает только setup-таймаут), и один игрок ходит бесконечно,
    # а у второго ход так и не наступает.
    battle_for_phase = BattleState.get_or_none(BattleState.game_id == game_id)
    if timer.game_phase == 'setup' and battle_for_phase is not None:
        logger.info(f'Фаза таймера игры {game_id} была \'setup\', но бой начался — переключаю на \'battle\'')
        GameTimer.update(game_phase='battle').where(GameTimer.game_id == game_id).execute()
        timer.game_phase = 'battle'

    # Фаза setup
    if timer.game_phase == 'setup':
        elapsed = now - timer.setup_start_time
        if elapsed >= timer.setup_time_limit:
            p1_setup = SetupStatus.get_or_none(game_id=game_id, user_id=game.player1_id)
            p2_setup = SetupStatus.get_or_none(game_id=game_id, user_id=game.player2_id) if game.player2_id else None

            loser_id = None
            if not p1_setup or p1_setup.done == 0:
                loser_id = game.player1_id
            elif not p2_setup or p2_setup.done == 0:
                loser_id = game.player2_id

            if loser_id:
                winner_id = game.player2_id if loser_id == game.player1_id else game.player1_id
                game.status = 'finished'
                game.save()
                BattleState.update(status='finished').where(BattleState.game_id == game_id).execute()
                log_game_event('timeout_finish', game_id, loser_id, {'reason': 'setup_timeout'})
                return False, {'ok': False, 'error': 'Время на расстановку вышло', 'winner': winner_id}
        return True, None

    # Фаза battle
    if timer.game_phase == 'battle':
        battle = BattleState.get_or_none(BattleState.game_id == game_id)
        if not battle:
            return True, None

        current_turn_player_id = battle.current_turn_player_id
        if not current_turn_player_id:
            return True, None

        turn_limit = timer.turn_time_limit

        # ГРУППОВОЙ БОЙ (pending_combat): отдельный 30-секундный таймер.
        # Если во время покер-боя истёк таймер хода, НЕ уничтожаем корабли
        # и НЕ отменяем групповой бой. Вместо этого просто передаём ход
        # групповой атаки противнику (следующему актору в pending_combat),
        # чтобы групповая атака продолжилась с другой стороны.
        battle_data = json.loads(battle.positions)
        pending_combat = battle_data.get('pending_combat')
        if pending_combat:
            turn_elapsed = now - battle.move_start_time
            if turn_elapsed >= turn_limit:
                logger.info(f'Групповой бой {game_id}: таймер хода истёк, передаю ход групповой атаки противнику без уничтожения кораблей')
                # НЕ вызываем _resolve_pending_combat (он уничтожает корабли).
                # Корабли остаются целыми, групповая атака НЕ отменяется.
                # Просто переключаем next_actor на противоположную сторону.
                _advance_poker_turn(pending_combat, battle_data)

                next_actor = pending_combat.get('next_actor')
                if next_actor == 'attacker':
                    next_actor_id = pending_combat.get('attacker_player_id')
                else:
                    next_actor_id = pending_combat.get('defender_player_id')

                if next_actor_id and battle.status != 'finished' and game.status != 'finished':
                    battle.current_turn_player_id = next_actor_id
                    battle.status = 'TURN_P2' if next_actor_id == game.player2_id else 'TURN_P1'
                    battle_data['current_turn'] = next_actor_id
                    battle_data['status'] = battle.status

                battle.move_start_time = now
                battle_data['move_timer'] = 30
                battle_data['pending_combat'] = pending_combat
                battle.positions = json.dumps(battle_data)
                battle.save()
                timer.current_turn_player_id = battle.current_turn_player_id
                timer.current_turn_start_time = battle.move_start_time
                timer.save()
                return True, None

        # Обрабатываем все просроченные интервалы подряд
        while True:
            turn_elapsed = now - battle.move_start_time
            if turn_elapsed < turn_limit:
                break

            # Применяем один штраф (1 секунда)
            penalty = 1
            if current_turn_player_id == game.player1_id:
                new_total = max(0, timer.total_time_p1 - penalty)
                timer.total_time_p1 = new_total
                battle.total_time_p1 = new_total
                loser_id = game.player1_id if new_total <= 0 else None
            else:
                new_total = max(0, timer.total_time_p2 - penalty)
                timer.total_time_p2 = new_total
                battle.total_time_p2 = new_total
                loser_id = game.player2_id if new_total <= 0 else None

            # Если общее время исчерпано – завершаем игру
            if loser_id:
                winner_id = game.player2_id if loser_id == game.player1_id else game.player1_id
                game.status = 'finished'
                game.save()
                battle.status = 'finished'
                battle.save()
                timer.save()
                log_game_event('timeout_finish', game_id, loser_id, {'reason': 'total_time_exhausted'})
                return False, {'ok': False, 'error': 'Ваше общее время истекло', 'winner': winner_id}

            # Таймаут хода: передаём ход сопернику и сбрасываем таймер
            opponent_id = get_opponent_id(game, current_turn_player_id)
            if opponent_id:
                current_turn_player_id = opponent_id
                battle.current_turn_player_id = opponent_id
                battle.status = 'TURN_P2' if opponent_id == game.player2_id else 'TURN_P1'
            battle.move_start_time = now

            logger.info(
                f'Штраф за просрочку хода в игре {game_id}: игрок {current_turn_player_id} -1 сек')

        # После цикла сохраняем изменения
        battle.save()
        timer.current_turn_player_id = battle.current_turn_player_id
        timer.current_turn_start_time = battle.move_start_time
        timer.save()

        # Синхронизируем total_time из timer в battle (на случай, если они разошлись)
        if battle.total_time_p1 != timer.total_time_p1 or battle.total_time_p2 != timer.total_time_p2:
            battle.total_time_p1 = timer.total_time_p1
            battle.total_time_p2 = timer.total_time_p2
            battle.save()

        return True, None

    return True, None


def is_game_paused(game_id: int) -> bool:
    pause = GamePause.select().where(
        (GamePause.game_id == game_id) & (GamePause.is_active == 1)
    ).first()
    return pause is not None

# FLASK ПРИЛОЖЕНИЕ
# =============================================================================

app = Flask(__name__)

# Фиксированный fallback-ключ, чтобы сессии переживали перезагрузку сервера.
# Приоритет: переменная окружения SECRET_KEY, затем ключ из файла .secret_key,
# затем фиксированный ключ (вместо os.urandom который всё ломает при рестарте).
_secret_from_env = os.environ.get('SECRET_KEY')
if _secret_from_env:
    app.secret_key = _secret_from_env
else:
    _secret_file = '.secret_key'
    try:
        if os.path.exists(_secret_file):
            with open(_secret_file, 'r', encoding='ascii') as f:
                app.secret_key = f.read().strip()
        else:
            import secrets as _secrets
            _generated = _secrets.token_hex(32)
            with open(_secret_file, 'w', encoding='ascii') as f:
                f.write(_generated)
            app.secret_key = _generated
    except Exception:
        # Крайний fallback — фиксированный ключ (не os.urandom!)
        app.secret_key = 'fixed-secret-key-2025-navy-battle-game-do-not-leak'

cookie_secure_env = os.environ.get('SESSION_COOKIE_SECURE', '').strip().lower()
cookie_secure = cookie_secure_env in ('1', 'true', 'yes', 'on')
cookie_samesite = os.environ.get('SESSION_COOKIE_SAMESITE')
if cookie_samesite is None:
    # Для cross-origin запросов с credentials SameSite=None обязателен
    # Если фронт на другом домене — используем None
    cookie_samesite = 'None' if cookie_secure else 'Lax'

app.config['SESSION_COOKIE_SAMESITE'] = cookie_samesite
app.config['SESSION_COOKIE_SECURE'] = cookie_secure
app.config['SESSION_COOKIE_HTTPONLY'] = False  # Позволяет JS читать куку для проверки авторизации
app.config['SESSION_COOKIE_DOMAIN'] = None
app.config['SESSION_COOKIE_PATH'] = '/'

# Список разрешённых origin'ов (CORS) — production и dev
_allowed_origins_from_env = os.environ.get('CORS_ORIGINS', '')
if _allowed_origins_from_env:
    allowed_origins = [o.strip() for o in _allowed_origins_from_env.split(',') if o.strip()]
elif os.environ.get('FLASK_ENV') == 'production':
    allowed_origins = [
        'https://admiral-igra.ru', 'https://www.admiral-igra.ru',  # боевой фронт
    ]
else:
    allowed_origins = [
        'http://localhost:3000', 'http://127.0.0.1:3000',
        'http://localhost:5173', 'http://127.0.0.1:5173',
        'http://localhost:5174', 'http://127.0.0.1:5174',
        'http://localhost:8080', 'http://127.0.0.1:8080',
        'http://10.2.0.2:5174', 'http://192.168.3.16:5174',
    ]

CORS(app, origins=allowed_origins, supports_credentials=True,
     allow_headers=['Content-Type', 'Authorization', 'X-Requested-With'],
     methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS', 'PATCH'])


# =============================================================================
# ИНИЦИАЛИЗАЦИЯ БД
# =============================================================================

def init_db() -> None:
    db.connect()
    db.create_tables([
        User, Queue, Game, Stats, SetupStatus, BattleState, PlayerShips,
        ChatMessage, PlayerSearch, OnlineUser, GameInvite, GameTimer, GamePause
    ])

    q_user, _ = User.get_or_create(email='q@q.q', defaults={
        'password': generate_password_hash('q'), 'nickname': 'q'
    })
    w_user, _ = User.get_or_create(email='w@w.w', defaults={
        'password': generate_password_hash('w'), 'nickname': 'w'
    })

    Stats.get_or_create(user=q_user)
    Stats.get_or_create(user=w_user)

    game, created = Game.get_or_create(
        id=25,
        defaults={
            'player1': q_user,
            'player2': w_user,
            'status': 'active'
        }
    )
    if not created:
        game.player1 = q_user
        game.player2 = w_user
        game.status = 'active'
        game.save()

    for uid in (q_user.id, w_user.id):
        ships = PlayerShips.get_or_none(game_id=25, user_id=uid)
        if not ships:
            PlayerShips.create(game_id=25, user_id=uid, ships=json.dumps([]))

    SetupStatus.get_or_create(game_id=25, user_id=q_user.id, defaults={'done': 0})
    SetupStatus.get_or_create(game_id=25, user_id=w_user.id, defaults={'done': 0})

    battle = BattleState.get_or_none(game_id=25)
    if not battle:
        p1_ships = PlayerShips.get(game_id=25, user_id=q_user.id)
        p2_ships = PlayerShips.get(game_id=25, user_id=w_user.id)
        ships1 = ensure_61_ships(json.loads(p1_ships.ships), 'top')
        ships2 = ensure_61_ships(json.loads(p2_ships.ships), 'bottom')
        battle_ships1 = [{
            'id': i, 'type': s['type'], 'x': s['x'], 'y': s['y'],
            'alive': True, 'size': s.get('size', 1)
        } for i, s in enumerate(ships1)]
        battle_ships2 = [{
            'id': i, 'type': s['type'], 'x': s['x'], 'y': s['y'],
            'alive': True, 'size': s.get('size', 1)
        } for i, s in enumerate(ships2)]
        now_ts = int(time.time())
        total_time = 15 * 60
        battle_data = {
            'positions': {str(q_user.id): battle_ships1, str(w_user.id): battle_ships2},
            'current_turn': q_user.id,
            'move_start_time': now_ts,
            'total_time_p1': total_time,
            'total_time_p2': total_time,
            'status': 'TURN_P1',
            'pauses_p1': {'long': 1, 'short': 1},
            'pauses_p2': {'long': 1, 'short': 1},
            'killed_ships_p1': {},
            'killed_ships_p2': {},
            'move_timer': 30,
            'turn_move_points': 0,
            'turn_actor_id': None
        }
        BattleState.create(
            game_id=25,
            positions=json.dumps(battle_data),
            current_turn_player_id=q_user.id,
            move_start_time=now_ts,
            total_time_p1=total_time,
            total_time_p2=total_time,
            status='TURN_P1'
        )

    timer = GameTimer.get_or_none(game_id=25)
    if not timer:
        now_ts = int(time.time())
        GameTimer.create(
            game_id=25,
            setup_start_time=now_ts,
            total_time_p1=900,
            total_time_p2=900,
            current_turn_start_time=now_ts,
            current_turn_player_id=q_user.id,
            game_phase='battle'
        )

    db.close()
    logger.info('Database initialized with test data')


# =============================================================================
# ОБРАБОТКА ОШИБОК
# =============================================================================

@app.errorhandler(500)
def internal_error(error: Exception) -> Tuple[Any, int]:
    logger.error(f"500 error: {error}")
    return jsonify({'ok': False, 'error': 'Внутренняя ошибка сервера'}), 500


@app.errorhandler(404)
def not_found_error(error: Exception) -> Tuple[Any, int]:
    logger.error(f"404 error: {error}")
    return jsonify({'ok': False, 'error': 'Страница не найдена'}), 404


@app.errorhandler(Exception)
def handle_exception(e: Exception) -> Tuple[Any, int]:
    logger.error(f"Unhandled exception: {e}")
    return jsonify({'ok': False, 'error': 'Неожиданная ошибка'}), 500


# =============================================================================
# API ЭНДПОИНТЫ
# =============================================================================

@app.route('/')
def index() -> Any:
    return jsonify({'ok': True, 'message': 'Морской Бой API работает'})


@app.route('/register', methods=['GET', 'POST'])
def register() -> Any:
    log_request('/register')
    if request.method == 'GET':
        return jsonify({'ok': False, 'error': 'Используйте POST метод для регистрации'})

    try:
        data = request.get_json()
        if not data:
            return jsonify({'ok': False, 'error': 'Нет данных в запросе'}), 400

        email = data.get('email')
        password = data.get('password')
        nickname = data.get('nickname')

        if not email or not password or not nickname:
            return jsonify({'ok': False, 'error': 'Все поля обязательны'}), 400

        existing = User.get_or_none(User.email == email)
        if existing:
            return jsonify({'ok': False, 'error': 'Пользователь с таким email уже существует'})

        password_hash = generate_password_hash(password)
        user = User.create(email=email, password=password_hash, nickname=nickname)
        Stats.create(user=user)

        session['user_id'] = user.id
        session['nickname'] = nickname

        log_user_action('register', user.id)
        return jsonify({'ok': True, 'user_id': user.id, 'nickname': nickname})
    except Exception as e:
        logger.error(f"Registration error: {e}")
        return jsonify({'ok': False, 'error': f'Внутренняя ошибка сервера: {str(e)}'}), 500


@app.route('/login', methods=['GET', 'POST'])
def login() -> Any:
    log_request('/login')
    if request.method == 'GET':
        return jsonify({'ok': False, 'error': 'Используйте POST метод для входа'})

    try:
        data = request.get_json()
        if not data:
            return jsonify({'ok': False, 'error': 'Нет данных в запросе'}), 400

        email = data.get('email')
        password = data.get('password')

        user = User.get_or_none(User.email == email)
        if user and check_password_hash(user.password, password):
            session['user_id'] = user.id
            session['nickname'] = user.nickname
            log_user_action('login', user.id)
            return jsonify({'ok': True, 'user_id': user.id, 'nickname': user.nickname})
        else:
            return jsonify({'ok': False, 'error': 'Неверный email или пароль'}), 401
    except Exception as e:
        logger.error(f"Login error: {e}")
        return jsonify({'ok': False, 'error': f'Внутренняя ошибка сервера: {str(e)}'}), 500


@app.route('/logout')
def logout() -> Any:
    log_request('/logout')
    session.clear()
    return jsonify({'ok': True})


@app.route('/session-check')
def session_check() -> Any:
    return jsonify({
        'ok': True, 'session': dict(session),
        'user_id': session.get('user_id'), 'nickname': session.get('nickname')
    })


@app.route('/menu')
def menu() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)
    update_user_activity(user_id, user.nickname)
    return jsonify({'ok': True, 'user_id': user_id, 'nickname': user.nickname})


@app.route('/stats')
def stats() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    stats = Stats.get_or_none(user_id=user_id)
    if not stats:
        stats = Stats.create(user_id=user_id)

    return jsonify({
        'ok': True, 'total_games': stats.games_played,
        'games_won': stats.games_won,
        'games_lost': stats.games_played - stats.games_won,
        'total_time_played': stats.total_time_played,
        'games_vs_friends': stats.games_vs_friends,
        'games_vs_random': stats.games_vs_random,
        'wins_vs_friends': stats.wins_vs_friends,
        'wins_vs_random': stats.wins_vs_random
    })


@app.route('/start_search', methods=['POST'])
def start_search() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)
    update_user_activity(user_id, user.nickname)
    cleanup_offline_users()
    set_user_searching(user_id, user.nickname, 1)

    online = OnlineUser.get_or_none(user_id=user_id)
    is_searching = online.is_searching if online else False
    return jsonify({'ok': True, 'searching': is_searching})


@app.route('/stop_search', methods=['POST'])
def stop_search() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)
    set_user_searching(user_id, user.nickname, 0)
    return jsonify({'ok': True, 'searching': False})


@app.route('/start_search', methods=['GET'])
def start_search_get() -> Any:
    return jsonify({'ok': False, 'error': 'Используйте POST метод для запуска поиска'}), 405


@app.route('/stop_search', methods=['GET'])
def stop_search_get() -> Any:
    return jsonify({'ok': False, 'error': 'Используйте POST метод для остановки поиска'}), 405


@app.route('/find_random')
def find_random() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)
    update_user_activity(user_id, user.nickname)
    cleanup_offline_users()

    game = Game.select().where(
        ((Game.player1_id == user_id) | (Game.player2_id == user_id)) &
        (Game.status == 'active')
    ).order_by(Game.id.desc()).first()
    if game:
        return jsonify({'ok': True, 'game_id': game.id})

    online = OnlineUser.get_or_none(user_id=user_id)
    if not online or not online.is_searching:
        set_user_searching(user_id, user.nickname, 1)
        online = OnlineUser.get_or_none(user_id=user_id)

    searching_users = get_searching_users()
    opponent = None
    for ou in searching_users:
        if ou.user_id != user_id:
            opponent = ou
            break

    if opponent:
        with db.atomic():
            game = Game.create(player1_id=user_id, player2_id=opponent.user_id, status='active')
            set_user_searching(user_id, user.nickname, 0)
            set_user_searching(opponent.user_id, opponent.nickname, 0)

            # Создаём все необходимые записи для случайной игры
            PlayerShips.create(game_id=game.id, user_id=user_id, ships=json.dumps([]))
            PlayerShips.create(game_id=game.id, user_id=opponent.user_id, ships=json.dumps([]))
            SetupStatus.create(game_id=game.id, user_id=user_id, done=0)
            SetupStatus.create(game_id=game.id, user_id=opponent.user_id, done=0)
            init_game_timer(game.id, user_id, opponent.user_id)

        return jsonify({'ok': True, 'game_id': game.id, 'opponent': opponent.nickname})
    else:
        return jsonify({'ok': True, 'waiting': True})


@app.route('/heartbeat', methods=['POST'])
def heartbeat() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_or_none(User.id == user_id)
    if user:
        update_user_activity(user_id, user.nickname)
        nickname = user.nickname
    else:
        nickname = 'Unknown'

    return jsonify({
        'ok': True, 'timestamp': int(time.time()),
        'ping': 'pong', 'your_id': user_id, 'nickname': nickname
    })


@app.route('/ping', methods=['GET', 'POST'])
def ping() -> Any:
    return jsonify({'status': 'online', 'timestamp': int(time.time()), 'message': 'Server is alive'})


@app.route('/online_players')
def online_players() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)
    update_user_activity(user_id, user.nickname)
    cleanup_offline_users()

    online_users = get_online_users()
    players = []
    for ou in online_users:
        game = Game.select().where(
            ((Game.player1_id == ou.user_id) | (Game.player2_id == ou.user_id)) &
            (Game.status.in_(['waiting', 'active']))
        ).order_by(Game.created_at.desc()).first()
        game_info = None
        if game:
            game_info = {
                'game_id': game.id,
                'invite_code': game.invite_code,
                'status': game.status
            }
        players.append({
            'user_id': ou.user_id,
            'nickname': ou.nickname,
            'is_searching': bool(ou.is_searching),
            'last_activity': ou.last_activity,
            'current_game': game_info
        })

    return jsonify({'ok': True, 'players': players, 'total': len(players)})


@app.route('/check_game')
def check_game() -> Any:
    if 'user_id' not in session:
        return jsonify({'game_id': None})
    user_id = session['user_id']
    game = Game.select().where(
        ((Game.player1_id == user_id) | (Game.player2_id == user_id)) &
        (Game.status == 'active')
    ).order_by(Game.id.desc()).first()
    return jsonify({'game_id': game.id if game else None})


@app.route('/play_friend', methods=['GET', 'POST'])
def play_friend() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)

    invite_code = str(random.randint(10000, 99999))
    while Game.select().where(Game.invite_code == invite_code).exists():
        invite_code = str(random.randint(10000, 99999))

    with db.atomic():
        game = Game.create(player1_id=user_id, status='waiting', invite_code=invite_code)
        init_game_timer(game.id, user_id, None)
        PlayerShips.create(game_id=game.id, user_id=user_id, ships=json.dumps([]))
        SetupStatus.create(game_id=game.id, user_id=user_id, done=0)

    frontend_url = request.headers.get('Origin') or request.headers.get('Referer', '')
    if not frontend_url or 'localhost' in frontend_url or '127.0.0.1' in frontend_url:
        frontend_url = 'http://localhost:5173'
    else:
        # Extract scheme+host from Origin header
        import re
        match = re.match(r'(https?://[^/]+)', frontend_url)
        frontend_url = match.group(1) if match else frontend_url.rstrip('/')

    return jsonify({
        'ok': True, 'game_id': game.id, 'invite_code': invite_code,
        'invite_link': f'{frontend_url}/game/{invite_code}'
    })


@app.route('/game/<invite_code>')
@app.route('/api/game/<invite_code>')
def game_invite(invite_code: str) -> Any:
    game = Game.get_or_none(Game.invite_code == invite_code)
    if not game:
        return jsonify({'ok': False, 'error': 'Игра не найдена'})

    if 'user_id' not in session:
        creator = User.get_by_id(game.player1_id)
        return jsonify({
            'ok': False, 'error': 'Не авторизован', 'action': 'login_required',
            'game_info': {
                'invite_code': invite_code,
                'creator': creator.nickname,
                'status': game.status,
                'has_second_player': game.player2_id is not None
            }
        })

    user_id = session['user_id']

    if game.status == 'waiting' and user_id != game.player1_id:
        with db.atomic():
            game.player2_id = user_id
            game.status = 'active'
            game.save()
            PlayerShips.create(game_id=game.id, user_id=user_id, ships=json.dumps([]))
            SetupStatus.create(game_id=game.id, user_id=user_id, done=0)
        return jsonify({'ok': True, 'game_id': game.id, 'invite_code': invite_code, 'role': 'joiner'})
    elif game.status == 'active' and (user_id == game.player1_id or user_id == game.player2_id):
        return jsonify({'ok': True, 'game_id': game.id, 'invite_code': invite_code, 'role': 'player'})
    elif user_id == game.player1_id:
        return jsonify({'ok': True, 'game_id': game.id, 'invite_code': invite_code, 'role': 'creator'})
    else:
        return jsonify({'ok': False, 'error': 'Вы не участник этой игры'})


@app.route('/check_opponent/<int:game_id>')
def check_opponent(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ready': False})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ready': False})

    opponent_id = game.player2_id if user_id == game.player1_id else game.player1_id
    if opponent_id:
        opponent = User.get_by_id(opponent_id)
        ships = PlayerShips.get_or_none(game_id=game_id, user_id=opponent_id)
        opponent_progress = 0
        if ships:
            ships_list = json.loads(ships.ships)
            opponent_progress = min(100.0, len(ships_list) / 61 * 100)
        return jsonify({
            'ready': True, 'opponent_joined': True,
            'opponent': {'id': opponent.id, 'nickname': opponent.nickname},
            'opponent_progress': opponent_progress
        })

    return jsonify({'ready': False, 'opponent_joined': False})


@app.route('/leave_game/<int:game_id>', methods=['POST'])
def leave_game(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': True})
    user_id = session['user_id']

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ok': True})

    with db.atomic():
        if user_id == game.player1_id:
            game.player1_id = None
        elif user_id == game.player2_id:
            game.player2_id = None
        game.save()

        if game.player1_id is None and game.player2_id is None:
            GameTimer.delete().where(GameTimer.game_id == game_id).execute()
            GamePause.delete().where(GamePause.game_id == game_id).execute()
            SetupStatus.delete().where(SetupStatus.game_id == game_id).execute()
            PlayerShips.delete().where(PlayerShips.game_id == game_id).execute()
            BattleState.delete().where(BattleState.game_id == game_id).execute()
            ChatMessage.delete().where(ChatMessage.game_id == game_id).execute()
            game.delete_instance()

    return jsonify({'ok': True})


@app.route('/setup_done/<int:game_id>', methods=['POST'])
def setup_done(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ok': False, 'error': 'Игра не найдена'})
    if user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Не ваша игра'})

    SetupStatus.replace(game_id=game_id, user_id=user_id, done=1).execute()
    return jsonify({'ok': True})


@app.route('/check_setup_done/<int:game_id>')
def check_setup_done(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ok': False, 'error': 'Игра не найдена'})
    if user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Не ваша игра'})

    p1_setup = SetupStatus.get_or_none(game_id=game_id, user_id=game.player1_id)
    p2_setup = SetupStatus.get_or_none(game_id=game_id, user_id=game.player2_id) if game.player2_id else None

    opponent_id = game.player2_id if user_id == game.player1_id else game.player1_id
    opponent_ships = PlayerShips.get_or_none(game_id=game_id, user_id=opponent_id)
    opponent_progress = 0
    if opponent_ships:
        ships = json.loads(opponent_ships.ships)
        opponent_progress = min(100.0, len(ships) / 61 * 100)

    battle_exists = BattleState.get_or_none(game_id=game_id) is not None

    if p1_setup and p1_setup.done and p2_setup and p2_setup.done:
        # АТОМАРНО инициализируем бой (только один из игроков это сделает) и
        # после инициализации ПРОВЕРЯЕМ, что BattleState действительно создан
        # с позициями ОБОИХ игроков. Это исключает гонку, когда один игрок уже
        # ушёл в бой, а второй застревает в бесконечной загрузке из-за
        # неудачного / запоздалого init_battle_state.
        try:
            if not battle_exists:
                with db.atomic():
                    # Повторная проверка внутри транзакции — защита от гонки двух
                    # одновременных опросов (один уже мог инициализировать).
                    if BattleState.get_or_none(game_id=game_id) is None:
                        init_battle_state(game_id, game.player1_id, game.player2_id)
                        battle_exists = True
        except Exception as e:
            logger.error(f'check_setup_done: не удалось инициализировать бой {game_id}: {e}')
            return jsonify({'ok': False, 'error': 'Не удалось начать бой'}), 500

        # Проверяем, что бой действительно готов: есть BattleState и позиции обоих игроков.
        ready_for_battle = False
        bs = BattleState.get_or_none(game_id=game_id)
        if bs:
            try:
                bdata = json.loads(bs.positions)
                pos = bdata.get('positions', {})
                ready_for_battle = (
                    str(game.player1_id) in pos
                    and str(game.player2_id) in pos
                    and len(pos.get(str(game.player1_id), [])) > 0
                    and len(pos.get(str(game.player2_id), [])) > 0
                )
            except Exception:
                ready_for_battle = False

        if ready_for_battle:
            return jsonify({
                'ready': True, 'opponent_progress': opponent_progress, 'battle_initialized': True,
                'player1_id': game.player1_id, 'player2_id': game.player2_id
            })
        # Бой ещё не готов полностью — не сигнализируем готовность, чтобы
        # клиент не уходил в "Загрузка битвы..." раньше времени.
        return jsonify({
            'ready': False, 'opponent_progress': opponent_progress,
            'battle_initialized': battle_exists,
            'player1_id': game.player1_id, 'player2_id': game.player2_id
        })

    return jsonify({
        'ready': False, 'opponent_progress': opponent_progress,
        'battle_initialized': battle_exists,
        'player1_id': game.player1_id, 'player2_id': game.player2_id
    })


@app.route('/save_ships/<int:game_id>', methods=['POST'])
def save_ships(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ok': False, 'error': 'Игра не найдена'})
    if user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Не ваша игра'})

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'ok': False, 'error': 'Некорректный JSON'}), 400
    is_player1 = (user_id == game.player1_id)
    zone = 'top' if is_player1 else 'bottom'
    ships_raw = data.get('ships', [])
    if ships_raw is None:
        ships_raw = []
    if not isinstance(ships_raw, list):
        return jsonify({'ok': False, 'error': 'ships должен быть списком'}), 400
    ships = ensure_61_ships(ships_raw, zone)

    PlayerShips.replace(game_id=game_id, user_id=user_id, ships=json.dumps(ships)).execute()
    return jsonify({'ok': True})


@app.route('/lobby')
def lobby() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})

    # Периодическая очистка мусора и брошенных игр (каждый 5-й запрос к лобби)
    _cleanup_counter = getattr(lobby, '_cleanup_counter', 0) + 1
    lobby._cleanup_counter = _cleanup_counter  # type: ignore[attr-defined]
    if _cleanup_counter % 5 == 0:
        cleanup_stale_games()
        cleanup_offline_users()

    empty_games = Game.select().where(Game.player1_id.is_null() & Game.player2_id.is_null())
    for game in empty_games:
        _delete_game_cascade(game.id)

    queue_players = (Queue
                     .select(Queue, User)
                     .join(User)
                     .where(Queue.user_id != session['user_id'])
                     .order_by(Queue.timestamp))

    players_in_queue = [{
        'user_id': q.user.id,
        'nickname': q.user.nickname,
        'waiting_since': q.timestamp
    } for q in queue_players]

    private_rooms = (Game
                     .select(Game, User)
                     .join(User, on=(Game.player1_id == User.id))
                     .where(Game.status == 'waiting', Game.invite_code.is_null(False), Game.player1_id.is_null(False))
                     .order_by(Game.created_at.desc()))

    rooms = []
    for g in private_rooms:
        rooms.append({
            'game_id': g.id,
            'invite_code': g.invite_code,
            'creator_id': g.player1.id,
            'creator_nickname': g.player1.nickname,
            'created_at': g.created_at,
        'invite_link': None  # Will be constructed on frontend
        })

    return jsonify({
        'ok': True,
        'players_in_queue': players_in_queue,
        'private_rooms': rooms
    })


@app.route('/create_private_room', methods=['POST'])
def create_private_room() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    old_games = Game.select().where(Game.player1_id == user_id, Game.player2_id.is_null())
    for g in old_games:
        _delete_game_cascade(g.id)

    invite_code = str(random.randint(10000, 99999))
    while Game.select().where(Game.invite_code == invite_code).exists():
        invite_code = str(random.randint(10000, 99999))

    with db.atomic():
        game = Game.create(player1_id=user_id, status='waiting', invite_code=invite_code)
        PlayerShips.create(game_id=game.id, user_id=user_id, ships=json.dumps([]))
        SetupStatus.create(game_id=game.id, user_id=user_id, done=0)
        init_game_timer(game.id, user_id, None)

    frontend_url = request.headers.get('Origin') or request.headers.get('Referer', '')
    if not frontend_url or 'localhost' in frontend_url or '127.0.0.1' in frontend_url:
        frontend_url = 'http://localhost:5173'
    else:
        import re
        match = re.match(r'(https?://[^/]+)', frontend_url)
        frontend_url = match.group(1) if match else frontend_url.rstrip('/')

    return jsonify({
        'ok': True, 'game_id': game.id, 'invite_code': invite_code,
        'invite_link': f'{frontend_url}/game/{invite_code}'
    })


@app.route('/auto_setup/<int:game_id>', methods=['POST'])
def auto_setup(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Не ваша игра'})

    data = request.get_json()
    placed_ships = data.get('placed_ships', []) if data else []

    is_player1 = (user_id == game.player1_id)
    zone = 'top' if is_player1 else 'bottom'
    final_ships = ensure_61_ships(placed_ships, zone)

    PlayerShips.replace(game_id=game_id, user_id=user_id, ships=json.dumps(final_ships)).execute()
    return jsonify({'ok': True, 'ships': final_ships})


@app.route('/notify_opponent_joined/<int:game_id>', methods=['POST'])
def notify_opponent_joined(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Не ваша игра'})

    opponent_id = game.player2_id if user_id == game.player1_id else game.player1_id
    if opponent_id:
        opponent = User.get_by_id(opponent_id)
        return jsonify({'ok': True, 'message': f'Противник {opponent.nickname} присоединился к игре!'})
    return jsonify({'ok': False, 'error': 'Противник не найден'})


@app.route('/chat/send/<int:game_id>', methods=['POST'])
def send_chat_message(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    data = request.get_json()
    message = data.get('message', '').strip()
    if not message:
        return jsonify({'ok': False, 'error': 'Сообщение не может быть пустым'})

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Не ваша игра'})

    ChatMessage.create(game_id=game_id, user_id=user_id, message=message)
    return jsonify({'ok': True, 'message': 'Сообщение отправлено'})


@app.route('/chat/messages/<int:game_id>')
def get_chat_messages(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    messages = (ChatMessage
                .select(ChatMessage, User)
                .join(User)
                .where(ChatMessage.game_id == game_id)
                .order_by(ChatMessage.timestamp))

    result = [{
        'id': m.id,
        'message': m.message,
        'timestamp': m.timestamp,
        'nickname': m.user.nickname
    } for m in messages]

    return jsonify({'ok': True, 'messages': result})


@app.route('/search/start', methods=['POST'])
def old_start_search() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    user = User.get_by_id(user_id)
    PlayerSearch.replace(user_id=user_id, nickname=user.nickname, status='searching').execute()
    return jsonify({'ok': True, 'message': 'Поиск начат'})


@app.route('/search/stop', methods=['POST'])
def old_stop_search() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    PlayerSearch.delete().where(PlayerSearch.user_id == user_id).execute()
    return jsonify({'ok': True, 'message': 'Поиск остановлен'})


@app.route('/search/players')
def old_get_searching_players() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    searches = PlayerSearch.select().where(
        (PlayerSearch.user_id != user_id) & (PlayerSearch.status == 'searching')
    ).order_by(PlayerSearch.created_at)

    players = [{
        'user_id': ps.user_id,
        'nickname': ps.nickname,
        'created_at': ps.created_at
    } for ps in searches]

    return jsonify({'ok': True, 'players': players})


@app.route('/invite/send', methods=['POST'])
def send_invite() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    data = request.get_json()
    to_user_id = data.get('to_user_id')
    if not to_user_id:
        return jsonify({'ok': False, 'error': 'Неверные данные'})

    to_user_search = PlayerSearch.get_or_none(PlayerSearch.user_id == to_user_id, PlayerSearch.status == 'searching')
    if not to_user_search:
        return jsonify({'ok': False, 'error': 'Игрок недоступен'})

    invite_code = str(random.randint(10000, 99999))
    while Game.select().where(Game.invite_code == invite_code).exists():
        invite_code = str(random.randint(10000, 99999))

    with db.atomic():
        game = Game.create(player1_id=user_id, status='waiting', invite_code=invite_code)
        init_game_timer(game.id, user_id, None)
        GameInvite.create(from_user_id=user_id, to_user_id=to_user_id, game_id=game.id)

    return jsonify({
        'ok': True, 'game_id': game.id, 'invite_code': invite_code, 'message': 'Приглашение отправлено'
    })


@app.route('/invite/check')
def check_invites() -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    invites = (GameInvite
               .select(GameInvite, Game, User)
               .join(Game)
               .switch(GameInvite)
               .join(User, on=(GameInvite.from_user_id == User.id))
               .where(GameInvite.to_user_id == user_id, GameInvite.status == 'pending')
               .order_by(GameInvite.created_at.desc()))

    result = [{
        'invite_id': inv.id,
        'game_id': inv.game.id,
        'invite_code': inv.game.invite_code,
        'from_nickname': inv.from_user.nickname,
        'created_at': inv.created_at
    } for inv in invites]

    return jsonify({'ok': True, 'invites': result})


@app.route('/invite/accept/<int:invite_id>', methods=['POST'])
def accept_invite(invite_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    invite = GameInvite.get_or_none(
        GameInvite.id == invite_id,
        GameInvite.to_user_id == user_id,
        GameInvite.status == 'pending'
    )
    if not invite:
        return jsonify({'ok': False, 'error': 'Приглашение не найдено'})

    with db.atomic():
        invite.status = 'accepted'
        invite.save()
        game = invite.game
        game.player2_id = user_id
        game.status = 'active'
        game.save()
        PlayerSearch.delete().where(PlayerSearch.user_id.in_([invite.from_user_id, user_id])).execute()

    return jsonify({'ok': True, 'game_id': game.id, 'message': 'Приглашение принято'})


@app.route('/invite/decline/<int:invite_id>', methods=['POST'])
def decline_invite(invite_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    invite = GameInvite.get_or_none(GameInvite.id == invite_id, GameInvite.to_user_id == user_id)
    if invite:
        invite.status = 'declined'
        invite.save()
    return jsonify({'ok': True, 'message': 'Приглашение отклонено'})


@app.route('/timer/status/<int:game_id>')
def get_timer_status(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
    if not timer:
        return jsonify({'ok': False, 'error': 'Таймер не найден'})

    active_pause = GamePause.select().where(
        GamePause.game_id == game_id, GamePause.is_active == 1
    ).first()
    is_paused = active_pause is not None
    now = int(time.time())

    if timer.game_phase == 'setup':
        elapsed = now - timer.setup_start_time
        remaining = max(0, timer.setup_time_limit - elapsed)
        return jsonify({
            'ok': True, 'phase': 'setup', 'remaining_time': remaining,
            'total_time_limit': timer.setup_time_limit, 'is_paused': is_paused
        })
    else:
        battle = BattleState.get_or_none(BattleState.game_id == game_id)
        if not battle:
            return jsonify({'ok': False, 'error': 'Состояние боя не найдено'})

        battle_data = json.loads(battle.positions)
        turn_elapsed = now - battle.move_start_time
        turn_remaining = max(0, timer.turn_time_limit - turn_elapsed)

        # ОБЩИЙ ТАЙМЕР МАТЧА (15 минут): вычисляем реальное оставшееся время
        # с учётом elapsed времени с начала хода. Источник времени — сервер.
        if battle.current_turn_player_id == user_id:
            total_base = timer.total_time_p1 if user_id == game.player1_id else timer.total_time_p2
        else:
            total_base = timer.total_time_p2 if user_id == game.player1_id else timer.total_time_p1

        # Вычитаем время текущего хода из общего таймера (если ход ещё не истёк)
        total_remaining = max(0, total_base - turn_elapsed)

        # ОБЩИЙ ТАЙМЕР МАТЧА (15:00) — общее время игры, источник истины на сервере.
        match_remaining = _compute_match_remaining(battle_data, now)

        return jsonify({
            'ok': True, 'phase': 'battle', 'turn_remaining': turn_remaining,
            'total_remaining': total_remaining, 'current_turn_player_id': battle.current_turn_player_id,
            'is_paused': is_paused, 'match_remaining': match_remaining
        })


@app.route('/pause/start/<int:game_id>', methods=['POST'])
def start_pause(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']
    data = request.get_json()
    pause_type = data.get('pause_type')
    if pause_type not in ('long', 'short'):
        return jsonify({'ok': False, 'error': 'Неверный тип паузы'})

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    used = GamePause.select().where(
        GamePause.game_id == game_id,
        GamePause.user_id == user_id,
        GamePause.pause_type == pause_type
    ).count()
    if used >= 1:
        return jsonify({'ok': False, 'error': f'Пауза типа {pause_type} уже использована'})

    active = GamePause.select().where(GamePause.game_id == game_id, GamePause.is_active == 1).first()
    if active:
        return jsonify({'ok': False, 'error': 'Пауза уже активна'})

    now = int(time.time())
    duration = 180 if pause_type == 'long' else 60
    GamePause.create(
        game_id=game_id,
        user_id=user_id,
        pause_type=pause_type,
        pause_start_time=now,
        pause_duration=duration
    )
    return jsonify({
        'ok': True, 'pause_type': pause_type, 'duration': duration,
        'message': f'Пауза {pause_type} начата'
    })


@app.route('/pause/end/<int:game_id>', methods=['POST'])
def end_pause(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    active = GamePause.select().where(
        GamePause.game_id == game_id, GamePause.is_active == 1
    ).first()
    if active:
        actual = int(time.time()) - active.pause_start_time
        actual = max(0, min(actual, active.pause_duration))
        _accumulate_pause_time(game_id, actual)
    GamePause.update(is_active=0).where(
        GamePause.game_id == game_id, GamePause.is_active == 1
    ).execute()
    return jsonify({'ok': True, 'message': 'Пауза завершена'})


@app.route('/pause/status/<int:game_id>')
def get_pause_status(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    pause = GamePause.select().where(
        GamePause.game_id == game_id, GamePause.is_active == 1
    ).first()
    if pause:
        now = int(time.time())
        elapsed = now - pause.pause_start_time
        remaining = max(0, pause.pause_duration - elapsed)
        return jsonify({
            'ok': True, 'is_paused': True, 'pause_type': pause.pause_type,
            'remaining_time': remaining, 'total_duration': pause.pause_duration
        })
    else:
        return jsonify({'ok': True, 'is_paused': False})


@app.route('/battle/state/<int:game_id>')
def battle_state(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    try:
        battle_data = json.loads(battle.positions)

        positions_data = battle_data.get('positions', {})
        changed = False
        for pid, ships in positions_data.items():
            for ship in ships:
                if 'revealed' not in ship:
                    ship['revealed'] = False
                    changed = True
        if changed:
            battle.positions = json.dumps(battle_data)
            battle.save()

        _resolve_delayed_finish_if_ready(battle_data, game, battle)
    except Exception as e:
        logger.error(f'Ошибка парсинга JSON для игры {game_id}: {e}')

    now = int(time.time())
    move_time_left = max(0, 30 - (now - battle.move_start_time))

    # Безопасное получение pauses из battle_data
    pauses_p1 = battle_data.get('pauses_p1', {'long': 1, 'short': 1})
    pauses_p2 = battle_data.get('pauses_p2', {'long': 1, 'short': 1})

    if user_id == game.player1_id:
        user_pauses, opponent_pauses = pauses_p1, pauses_p2
        user_total_time = battle.total_time_p1
        opponent_total_time = battle.total_time_p2
    else:
        user_pauses, opponent_pauses = pauses_p2, pauses_p1
        user_total_time = battle.total_time_p2
        opponent_total_time = battle.total_time_p1

    # ОБЩИЙ ТАЙМЕР МАТЧА (15:00) — общее время игры, источник истины на сервере.
    match_remaining = _compute_match_remaining(battle_data, now)

    return jsonify({
        'ok': True,
        'positions': battle_data['positions'],
        'groups': battle_data.get('groups', {}),
        'pending_combat': battle_data.get('pending_combat'),
        'current_turn': battle.current_turn_player_id,
        'status': battle.status,
        'move_time_left': move_time_left,
        'total_time_p1': battle.total_time_p1,
        'total_time_p2': battle.total_time_p2,
        'pauses_p1': user_pauses,
        'pauses_p2': opponent_pauses,
        'killed_ships_p1': battle_data.get('killed_ships_p1', {}),
        'killed_ships_p2': battle_data.get('killed_ships_p2', {}),
        'user_total_time': user_total_time,
        'opponent_total_time': opponent_total_time,
        'player1_id': game.player1_id,
        'player2_id': game.player2_id,
        'match_remaining': match_remaining,
        'server_time': now
    })


@app.route('/battle/combat_action/<int:game_id>', methods=['POST'])
def battle_combat_action(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game or user_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'Доступ запрещен'})

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    if is_game_paused(game_id):
        return jsonify({'ok': False, 'error': 'Игра на паузе'})

    battle_data = json.loads(battle.positions)
    pending = battle_data.get('pending_combat')
    if not pending:
        return jsonify({'ok': False, 'error': 'Нет активного боя'})

    # При активном покер-бое разрешаем ход ОБОИМ участникам (атакующему и защитнику)
    if user_id not in (pending.get('attacker_player_id'), pending.get('defender_player_id')):
        return jsonify({'ok': False, 'error': 'Вы не участник боя'})

    data = request.get_json() or {}
    action = data.get('action')
    # Поддерживаем дополнительные действия из фронтенда: select_piece, finish, retreat
    if action not in ('reveal', 'stop', 'select_piece', 'finish', 'retreat'):
        return jsonify({'ok': False, 'error': 'Некорректное действие'})

    role = 'attacker' if user_id == pending.get('attacker_player_id') else 'defender'
    if pending.get('next_actor') and pending.get('next_actor') != role:
        return jsonify({'ok': False, 'error': 'Сейчас ход в бою за другой стороной'})

    # Resolve orders
    attacker_ship_ids = pending.get('attacker_ship_ids') or []
    defender_ship_ids = pending.get('defender_ship_ids') or []
    a_revealed_n = int(pending.get('attacker_revealed_n') or 0)
    d_revealed_n = int(pending.get('defender_revealed_n') or 0)

    if action == 'reveal':
        # Reveal mechanic: игрок выбирает какой фишку показать. В групповых боях
        # раскрытие происходит по порядку pending_ship_ids, чтобы ближайшие к цели
        # показывались первыми вне зависимости от клика игрока.
        selected_ship_ids = data.get('ship_ids') or []
        
        logger.info(f'Reveal action: role={role}, selected_ship_ids={selected_ship_ids}')

        if not _validate_pending_combat_reveal_selection(pending, battle_data, role, selected_ship_ids):
            return jsonify({'ok': False, 'error': 'Неверный выбор фишек для показа'})

        if selected_ship_ids:
            if role == 'attacker':
                already_revealed = set(pending.get('attacker_revealed_ids') or [])
                valid_selected_count = sum(1 for sid in selected_ship_ids if sid not in already_revealed and sid in attacker_ship_ids)
            else:
                already_revealed = set(pending.get('defender_revealed_ids') or [])
                valid_selected_count = sum(1 for sid in selected_ship_ids if sid not in already_revealed and sid in defender_ship_ids)
            reveal_count = max(1, valid_selected_count)
        else:
            reveal_count = 1

        # If specific ship IDs were selected by the player, use selected_ids mode
        # to reveal exactly those ships (not just first N in order)
        if selected_ship_ids:
            try:
                selected_ship_ids = [int(sid) for sid in selected_ship_ids]
            except Exception:
                pass
            new_ids = _reveal_pending_combat_ships_in_order(pending, battle_data, role, reveal_count, selected_ids=selected_ship_ids)
        else:
            new_ids = _reveal_pending_combat_ships_in_order(pending, battle_data, role, reveal_count)
        if not new_ids:
            return jsonify({'ok': False, 'error': 'Все выбранные фишки уже раскрыты'})
        logger.info(f'{role.capitalize()} revealed ordered ships: {new_ids}')

        # Сбрасываем таймер хода после каждого reveal в групповом бою
        battle_data['move_timer'] = 30
        battle.move_start_time = int(time.time())

        _advance_poker_turn(pending, battle_data)

        # Автоматически завершаем бой если ВСЕ фишки с обеих сторон раскрыты
        a_all_revealed = int(pending.get('attacker_revealed_n') or 0) >= len(attacker_ship_ids)
        d_all_revealed = int(pending.get('defender_revealed_n') or 0) >= len(defender_ship_ids)
        if a_all_revealed and d_all_revealed:
            logger.info(f'Auto-finishing combat: all ships revealed (a={pending.get("attacker_revealed_n")}/{len(attacker_ship_ids)}, d={pending.get("defender_revealed_n")}/{len(defender_ship_ids)})')
            battle_info = _resolve_pending_combat(battle_data, game, battle)
            if battle.status != 'finished' and game.status != 'finished':
                opponent_id = get_opponent_id(game, user_id)
                if opponent_id:
                    battle.current_turn_player_id = opponent_id
                    battle.move_start_time = int(time.time())
                    battle.status = 'TURN_P2' if battle.current_turn_player_id == game.player2_id else 'TURN_P1'
                    battle_data['move_timer'] = 30
                    timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
                    if timer:
                        timer.current_turn_player_id = battle.current_turn_player_id
                        timer.current_turn_start_time = battle.move_start_time
                        timer.save()
            battle.positions = json.dumps(battle_data)
            battle.save()
            return jsonify({'ok': True, 'battle': battle_data, 'battle_info': battle_info})

        # Обновляем pending_combat в battle_data с новым next_actor
        battle_data['pending_combat'] = pending

        # Обновляем текущий ход в бою согласно следующему актору
        next_actor = pending.get('next_actor')
        if next_actor == 'attacker':
            next_actor_id = pending.get('attacker_player_id')
        else:
            next_actor_id = pending.get('defender_player_id')
        if next_actor_id:
            battle.current_turn_player_id = next_actor_id
            battle.status = 'TURN_P2' if next_actor_id == game.player2_id else 'TURN_P1'
            battle_data['current_turn'] = next_actor_id
            battle_data['status'] = battle.status

    if action == 'select_piece':
        # Выбираем фишку для раскрытия/дальнейшего действия
        ship_id = data.get('ship_id')
        try:
            ship_id = int(ship_id)
        except Exception:
            return jsonify({'ok': False, 'error': 'Некорректный ID фишки'})

        # Убедимся, что фишка принадлежит игроку и жива
        my_ships = battle_data.get('positions', {}).get(str(user_id), []) or []
        ship = next((s for s in my_ships if s.get('id') == ship_id and s.get('alive', True)), None)
        if not ship:
            return jsonify({'ok': False, 'error': 'Фишка не найдена или уничтожена'})

        pending['selected_ship_id'] = ship_id
        # Небольшое уведомление для клиента
        pending['notification'] = f"Фишка {ship_id} выбрана"

        battle_data['pending_combat'] = pending
        battle.positions = json.dumps(battle_data)
        battle.save()
        return jsonify({'ok': True, 'battle': battle_data, 'pending_combat': pending})

    if action == 'stop':
        # Stop immediately resolves with currently revealed strengths
        battle_info = _resolve_pending_combat(battle_data, game, battle)

        # If game not finished, pass turn to opponent after combat resolution
        if battle.status != 'finished' and game.status != 'finished':
            opponent_id = get_opponent_id(game, user_id)
            if opponent_id:
                battle.current_turn_player_id = opponent_id
                battle.move_start_time = int(time.time())
                battle.status = 'TURN_P2' if battle.current_turn_player_id == game.player2_id else 'TURN_P1'
                battle_data['move_timer'] = 30  # Сбрасываем таймер хода

                timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
                if timer:
                    timer.current_turn_player_id = battle.current_turn_player_id
                    timer.current_turn_start_time = battle.move_start_time
                    timer.save()

        battle.positions = json.dumps(battle_data)
        battle.save()
        return jsonify({'ok': True, 'battle': battle_data, 'battle_info': battle_info})

    if action == 'finish':
        # Explicit finish (frontend 'finish') — resolve current pending combat.
        # Если была выбрана фишка для показа, то сначала автоматически раскрываем её
        # в порядке группы и даём второй стороне короткое время увидеть её.
        selected_ship_ids = data.get('ship_ids') or []
        finish_requested_at = pending.get('finish_requested_at')
        if selected_ship_ids:
            try:
                selected_ship_ids = [int(sid) for sid in selected_ship_ids]
            except Exception:
                selected_ship_ids = [sid for sid in selected_ship_ids if isinstance(sid, int)]

            if role == 'attacker':
                already_revealed = set(pending.get('attacker_revealed_ids') or [])
                valid_selected_count = sum(1 for sid in selected_ship_ids if sid not in already_revealed and sid in attacker_ship_ids)
            else:
                already_revealed = set(pending.get('defender_revealed_ids') or [])
                valid_selected_count = sum(1 for sid in selected_ship_ids if sid not in already_revealed and sid in defender_ship_ids)

            if valid_selected_count and not finish_requested_at:
                _reveal_pending_combat_ships_in_order(pending, battle_data, role, valid_selected_count)
                pending['finish_requested_at'] = int(time.time())
                pending['finish_delay_seconds'] = 2
                pending['finish_initiator_id'] = user_id
                battle_data['pending_combat'] = pending
                battle.positions = json.dumps(battle_data)
                battle.save()
                return jsonify({'ok': True, 'battle': battle_data, 'pending_combat': pending})

        selected_ship_id = pending.get('selected_ship_id')
        if not selected_ship_ids and selected_ship_id is not None:
            if role == 'attacker':
                already_revealed = set(pending.get('attacker_revealed_ids') or [])
                should_reveal = selected_ship_id in attacker_ship_ids and selected_ship_id not in already_revealed
            else:
                already_revealed = set(pending.get('defender_revealed_ids') or [])
                should_reveal = selected_ship_id in defender_ship_ids and selected_ship_id not in already_revealed

            if should_reveal and not finish_requested_at:
                _reveal_pending_combat_ships_in_order(pending, battle_data, role, 1)
                pending['finish_requested_at'] = int(time.time())
                pending['finish_delay_seconds'] = 2
                pending['finish_initiator_id'] = user_id
                battle_data['pending_combat'] = pending
                battle.positions = json.dumps(battle_data)
                battle.save()
                return jsonify({'ok': True, 'battle': battle_data, 'pending_combat': pending})

        if finish_requested_at:
            finish_delay = int(pending.get('finish_delay_seconds') or 2)
            if int(time.time()) < int(finish_requested_at) + finish_delay:
                battle.positions = json.dumps(battle_data)
                battle.save()
                return jsonify({'ok': True, 'battle': battle_data, 'pending_combat': pending})

        battle_info = _resolve_pending_combat(battle_data, game, battle)

        # Передача хода оппоненту, если бой не завершён
        if battle.status != 'finished' and game.status != 'finished':
            opponent_id = get_opponent_id(game, user_id)
            if opponent_id:
                battle.current_turn_player_id = opponent_id
                battle.move_start_time = int(time.time())
                battle.status = 'TURN_P2' if battle.current_turn_player_id == game.player2_id else 'TURN_P1'
                battle_data['move_timer'] = 30

                timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
                if timer:
                    timer.current_turn_player_id = battle.current_turn_player_id
                    timer.current_turn_start_time = battle.move_start_time
                    timer.save()

        battle.positions = json.dumps(battle_data)
        battle.save()
        return jsonify({'ok': True, 'battle': battle_data, 'battle_info': battle_info})

    if action == 'retreat':
        # Retreat: destroy only REVEALED ships of the losing side, unrevealed ships remain alive
        pending = battle_data.get('pending_combat') or {}
        attacker_player_id = pending.get('attacker_player_id')
        defender_player_id = pending.get('defender_player_id')
        attacker_ship_ids = pending.get('attacker_ship_ids') or []
        defender_ship_ids = pending.get('defender_ship_ids') or []
        a_revealed_n = int(pending.get('attacker_revealed_n') or 0)
        d_revealed_n = int(pending.get('defender_revealed_n') or 0)

        a_ships_all = battle_data.get('positions', {}).get(str(attacker_player_id), []) or []
        d_ships_all = battle_data.get('positions', {}).get(str(defender_player_id), []) or []

        a_by_id = {s.get('id'): s for s in a_ships_all if s.get('alive', True)}
        d_by_id = {s.get('id'): s for s in d_ships_all if s.get('alive', True)}

        a_ordered = [a_by_id.get(i) for i in attacker_ship_ids if i in a_by_id]
        d_ordered = [d_by_id.get(i) for i in defender_ship_ids if i in d_by_id]
        a_ordered = [s for s in a_ordered if s]
        d_ordered = [s for s in d_ordered if s]

        a_strength = _poker_strength(a_ordered, a_revealed_n)
        d_strength = _poker_strength(d_ordered, d_revealed_n)

        attacker_destroyed = False
        defender_destroyed = False
        if a_strength > d_strength:
            defender_destroyed = True
        elif d_strength > a_strength:
            attacker_destroyed = True
        else:
            attacker_destroyed = True
            defender_destroyed = True

        # При retreat уничтожаем только РАСКРЫТЫЕ корабли проигравшей стороны
        if attacker_destroyed:
            for s in a_ordered[:a_revealed_n]:
                s['alive'] = False
                s['revealed'] = True
        if defender_destroyed:
            for s in d_ordered[:d_revealed_n]:
                s['alive'] = False
                s['revealed'] = True

        # Clear pending combat
        battle_data.pop('pending_combat', None)

        winner_id = check_victory(battle_data, game)
        if winner_id is not None:
            battle.status = 'finished'
            game.status = 'finished'
            game.save()
            battle_data['status'] = 'finished'
            battle_data['winner_id'] = winner_id
            battle.positions = json.dumps(battle_data)
            battle.save()

        battle_info = {
            'attacker_destroyed': attacker_destroyed,
            'defender_destroyed': defender_destroyed,
            'attacker_strength': a_strength,
            'defender_strength': d_strength,
            'attacker_ship_ids': attacker_ship_ids,
            'defender_ship_ids': defender_ship_ids,
            'attacker_revealed_n': a_revealed_n,
            'defender_revealed_n': d_revealed_n,
            'retreated_ships': [],
        }

        if battle.status != 'finished' and game.status != 'finished':
            opponent_id = get_opponent_id(game, user_id)
            if opponent_id:
                battle.current_turn_player_id = opponent_id
                battle.move_start_time = int(time.time())
                battle.status = 'TURN_P2' if battle.current_turn_player_id == game.player2_id else 'TURN_P1'
                battle_data['move_timer'] = 30

                timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
                if timer:
                    timer.current_turn_player_id = battle.current_turn_player_id
                    timer.current_turn_start_time = battle.move_start_time
                    timer.save()

        battle.positions = json.dumps(battle_data)
        battle.save()
        return jsonify({'ok': True, 'battle': battle_data, 'battle_info': battle_info})

    # If both sides can't improve and equal strengths, allow stop to resolve; otherwise continue
    battle.positions = json.dumps(battle_data)
    battle.save()
    return jsonify({'ok': True, 'battle': battle_data, 'pending_combat': battle_data.get('pending_combat')})


@app.route('/battle/torpedo_directions/<int:game_id>', methods=['POST'])
def get_torpedo_directions(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    if battle.current_turn_player_id != user_id:
        return jsonify({'ok': False, 'error': 'Не ваш ход'})

    battle_data = json.loads(battle.positions)
    data = request.get_json(silent=True) or {}
    tk_id = data.get('tk_id')
    t_id = data.get('t_id')
    if not tk_id or not t_id:
        return jsonify({'ok': False, 'error': 'Требуются ID торпедного катера и торпеды'})

    try:
        tk_id = int(tk_id)
        t_id = int(t_id)
    except Exception:
        return jsonify({'ok': False, 'error': 'Некорректные ID торпеды/катера'})

    my_ships = battle_data['positions'].get(str(user_id), [])
    tk_ship = next((s for s in my_ships if s.get('id') == tk_id and s.get('alive', True)), None)
    t_ship = next((s for s in my_ships if s.get('id') == t_id and s.get('alive', True)), None)

    if not tk_ship or tk_ship['type'] != 'ТК':
        return jsonify({'ok': False, 'error': 'Торпедный катер не найден'})
    if not t_ship or t_ship['type'] != 'Т':
        return jsonify({'ok': False, 'error': 'Торпеда не найдена'})

    # Торпеда должна быть рядом со своим торпедным катером (радиус 1, включая диагональ).
    # Направление "вперёд" для выстрела задаётся вектором от ТК к торпеде.
    dx0 = abs(t_ship.get('x') - tk_ship.get('x'))
    dy0 = abs(t_ship.get('y') - tk_ship.get('y'))
    if max(dx0, dy0) != 1 or (dx0 == 0 and dy0 == 0):
        return jsonify({'ok': False, 'error': 'Торпеда должна стоять рядом с торпедным катером'})

    enemy_id = get_opponent_id(Game.get_by_id(game_id), user_id)
    enemy_ships = battle_data['positions'].get(str(enemy_id), [])
    enemy_cells = {(s.get('x'), s.get('y')) for s in enemy_ships if s.get('alive', True)}
    my_cells = {(s.get('x'), s.get('y')) for s in my_ships if s.get('alive', True)}
    occupied_cells = my_cells | enemy_cells

    # Направление "вперёд" = от ТК к Т.
    fdx = t_ship['x'] - tk_ship['x']
    fdy = t_ship['y'] - tk_ship['y']
    if fdx != 0:
        fdx = 1 if fdx > 0 else -1
    if fdy != 0:
        fdy = 1 if fdy > 0 else -1
    ldx, ldy = -fdy, fdx

    def _in_bounds(px: int, py: int) -> bool:
        return 0 <= px < 14 and 0 <= py < 15

    def _zone_cells():
        res = set()
        tx, ty = t_ship['x'], t_ship['y']
        # d=1: 3 клетки (лево, центр, право)
        for s in (-1, 0, 1):
            res.add((tx + fdx * 1 + ldx * s, ty + fdy * 1 + ldy * s))
        # d=2: 3 клетки (лево, центр, право)
        # НОВОЕ УТОЧНЕНИЕ: если на d=2 стоит враг (центр), то боковые (лево/право) не атакуются?
        # Пользователь сказал: "клеточки справа и слева от красной(от врага) не должны быть атакуемыми! Только в случае когда враг через клетку от торпеды."
        # Это значит на d=2 если есть враг в центре, бока d=2 убираем.
        for s in (-1, 0, 1):
            res.add((tx + fdx * 2 + ldx * s, ty + fdy * 2 + ldy * s))
        # d=3: только центральная клетка
        res.add((tx + fdx * 3, ty + fdy * 3))
        return {(x, y) for (x, y) in res if _in_bounds(x, y)}

    def _is_clear_path(target_x: int, target_y: int) -> bool:
        """Проверка препятствий для расширенной зоны.
        Если на пути (по центральной линии) стоит корабль, он блокирует клетки дальше.
        """
        tx, ty = t_ship['x'], t_ship['y']
        rel_x = target_x - tx
        rel_y = target_y - ty

        # Определяем дистанцию d и смещение s
        target_d = None
        target_s = None
        
        # d=1, 2, 3
        for d in (1, 2, 3):
            for s in (-1, 0, 1):
                if rel_x == fdx * d + ldx * s and rel_y == fdy * d + ldy * s:
                    target_d = d
                    target_s = s
                    break
            if target_d: break

        if not target_d: return False
        if (target_x, target_y) in my_cells: return False

        # Блокировка: d=1 (центр) блокирует d=2 (центр) и d=3 (центр)
        # Блокировка: d=2 (центр) блокирует d=3 (центр)
        if target_s == 0:
            if target_d >= 2:
                cx, cy = tx + fdx * 1, ty + fdy * 1
                if (cx, cy) in occupied_cells: return False
            if target_d >= 3:
                cx, cy = tx + fdx * 2, ty + fdy * 2
                if (cx, cy) in occupied_cells: return False
        
        # Для боковых клеток d=2:
        # Если в центре d=2 (враг), то бока d=2 недоступны
        if target_s != 0 and target_d == 2:
            # Проверяем центр d=2
            mid_x, mid_y = tx + fdx * 2, ty + fdy * 2
            # Если в центре на d=2 кто-то есть (враг), боковые d=2 отключаем
            if (mid_x, mid_y) in enemy_cells:
                return False
            
            # Также стандартная блокировка от d=1 (бок)
            cx, cy = tx + fdx * 1 + ldx * target_s, ty + fdy * 1 + ldy * target_s
            if (cx, cy) in occupied_cells: return False

        return True

    zone_cells = []
    # Собираем все клетки зоны
    for d in (1, 2):
        for s in (-1, 0, 1):
            x = t_ship['x'] + fdx * d + ldx * s
            y = t_ship['y'] + fdy * d + ldy * s
            if _in_bounds(x, y) and _is_clear_path(x, y):
                zone_cells.append([x, y])
    
    # d=3: только центр
    x, y = t_ship['x'] + fdx * 3, t_ship['y'] + fdy * 3
    if _in_bounds(x, y) and _is_clear_path(x, y):
        zone_cells.append([x, y])

    directions = []
    if zone_cells:
        directions.append({'direction': 'ZONE', 'target_positions': zone_cells})

    return jsonify({
        'ok': True, 'directions': directions,
        'tk_position': {'x': tk_ship['x'], 'y': tk_ship['y']},
        't_position': {'x': t_ship['x'], 'y': t_ship['y']}
    })


@app.route('/battle/air_directions/<int:game_id>', methods=['POST'])
def get_air_attack_directions(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    if battle.current_turn_player_id != user_id:
        return jsonify({'ok': False, 'error': 'Не ваш ход'})

    if is_game_paused(game_id):
        return jsonify({'ok': False, 'error': 'Игра на паузе'})

    battle_data = json.loads(battle.positions)
    data = request.get_json()
    a_id = data.get('a_id')
    s_id = data.get('s_id')
    if not a_id or not s_id:
        return jsonify({'ok': False, 'error': 'Требуются ID авианосца и самолета'})

    my_ships = battle_data['positions'].get(str(user_id), [])
    aircraft_carrier = next((s for s in my_ships if s.get('id') == a_id and s.get('alive', True)), None)
    aircraft = next((s for s in my_ships if s.get('id') == s_id and s.get('alive', True)), None)

    if not aircraft_carrier or aircraft_carrier['type'] != 'А':
        return jsonify({'ok': False, 'error': 'Авианосец не найден'})
    if not aircraft or aircraft['type'] != 'С':
        return jsonify({'ok': False, 'error': 'Самолет не найден'})

    # Самолет должен быть рядом с авианосцем (по соседству)
    dx = abs(aircraft_carrier['x'] - aircraft['x'])
    dy = abs(aircraft_carrier['y'] - aircraft['y'])
    if max(dx, dy) != 1 or (dx == 0 and dy == 0):
        return jsonify({'ok': False, 'error': 'Самолет должен быть рядом с авианосцем'})

    # Определяем сторону игрока для направления "вперёд"
    # Player 1 (сверху, y=0-4): вперёд = вниз (S, y+1)
    # Player 2 (снизу, y=10-14): вперёд = вверх (N, y-1)
    my_ships_y_values = [s.get('y', 0) for s in my_ships if s.get('alive', True)]
    avg_y = sum(my_ships_y_values) / len(my_ships_y_values) if my_ships_y_values else 7
    
    # Возможные направления: только вперёд (по вертикали)
    directions = []
    if avg_y < 7:
        # Player 1 - вперёд вниз
        dir_map = {'S': (0, 1)}
    else:
        # Player 2 - вперёд вверх  
        dir_map = {'N': (0, -1)}

    # Самолет может атаковать только если он стоит "перед" авианосцем,
    # то есть самолет находится между авианосцем и направлением атаки (самолет впереди).
    # Для Player 1 (атака вниз): самолет должен быть ниже авианосца (y > carrier.y).
    # Для Player 2 (атака вверх): самолет должен быть выше авианосца (y < carrier.y).
    if avg_y < 7:
        if not (aircraft['x'] == aircraft_carrier['x'] and aircraft['y'] > aircraft_carrier['y']):
            return jsonify({'ok': False, 'error': 'Самолет должен стоять впереди авианосца'} )
    else:
        if not (aircraft['x'] == aircraft_carrier['x'] and aircraft['y'] < aircraft_carrier['y']):
            return jsonify({'ok': False, 'error': 'Самолет должен стоять впереди авианосца'} )
    
    x, y = aircraft['x'], aircraft['y']
    
    for direction, (dx, dy) in dir_map.items():
        target_positions = []
        valid = True
        tx, ty = x, y
        
        # Проверяем 5 клеток вперед
        for step in range(5):
            tx += dx
            ty += dy
            if tx < 0 or tx >= 14 or ty < 0 or ty >= 15:
                # За пределами поля - направление невалидно
                valid = False
                break
            target_positions.append([tx, ty])
        
        if valid and target_positions:
            directions.append({
                'direction': direction,
                'target_positions': target_positions
            })

    return jsonify({
        'ok': True, 'directions': directions,
        'aircraft_carrier_position': {'x': aircraft_carrier['x'], 'y': aircraft_carrier['y']},
        'aircraft_position': {'x': aircraft['x'], 'y': aircraft['y']}
    })


@app.route('/battle/create_group/<int:game_id>', methods=['POST'])
def create_group(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    if battle.current_turn_player_id != user_id:
        return jsonify({'ok': False, 'error': 'Не ваш ход'})

    if is_game_paused(game_id):
        return jsonify({'ok': False, 'error': 'Игра на паузе'})

    battle_data = json.loads(battle.positions)

    # Нельзя создавать/менять группы во время интерактивного боя (Покер)
    if battle_data.get('pending_combat'):
        return jsonify({'ok': False, 'error': 'Идёт бой (Покер). Сначала завершите бой.'})

    data = request.get_json() or {}
    ship_ids = data.get('ship_ids', [])
    ship_ids = list(ship_ids or [])
    is_auto = bool(data.get('is_auto', False))
    # Убираем дубликаты, сохраняя порядок
    seen = set()
    ship_ids = [sid for sid in ship_ids if not (sid in seen or seen.add(sid))]
    if len(ship_ids) < 2 or len(ship_ids) > 3:
        return jsonify({'ok': False, 'error': 'Выберите 2-3 корабля для группы'})

    my_ships = battle_data['positions'].get(str(user_id), [])
    group_ships = [s for s in my_ships if s.get('id') in ship_ids and s.get('alive', True)]
    if len(group_ships) != len(ship_ids):
        return jsonify({'ok': False, 'error': 'Некоторые корабли не найдены или мертвы'})

    if any(s.get('group_id') for s in group_ships):
        return jsonify({'ok': False, 'error': 'Один или несколько кораблей уже состоят в группе'})

    ship_types = [s['type'] for s in group_ships]
    can_group, error_message = can_ships_be_grouped(ship_types)
    if not can_group:
        return jsonify({'ok': False, 'error': error_message})

    if not are_ships_adjacent(group_ships):
        return jsonify({'ok': False, 'error': 'Корабли должны находиться рядом'})

    group_id = f"group_{int(time.time())}_{random.randint(1000, 9999)}"
    total_strength = sum(get_ship_strength(s['type']) for s in group_ships)

    for ship in group_ships:
        ship['group_id'] = group_id

    if 'groups' not in battle_data:
        battle_data['groups'] = {}

    battle_data['groups'][group_id] = {
        'id': group_id, 'ships': ship_ids, 'total_strength': total_strength,
        'leader_id': ship_ids[0], 'created_by': user_id, 'ship_type': ship_types[0], 'ship_count': len(group_ships),
        'is_auto': is_auto,
    }

    battle.positions = json.dumps(battle_data)
    battle.save()
    return jsonify({'ok': True, 'group': {'group_id': group_id, 'total_strength': total_strength}, 'battle': battle_data})


@app.route('/battle/disband_group/<int:game_id>', methods=['POST'])
def disband_group_endpoint(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    if battle.current_turn_player_id != user_id:
        return jsonify({'ok': False, 'error': 'Не ваш ход'})

    if is_game_paused(game_id):
        return jsonify({'ok': False, 'error': 'Игра на паузе'})

    battle_data = json.loads(battle.positions)

    # Нельзя расформировывать группы во время интерактивного боя (Покер)
    if battle_data.get('pending_combat'):
        return jsonify({'ok': False, 'error': 'Идёт бой (Покер). Сначала завершите бой.'})

    data = request.get_json()
    group_id = data.get('group_id')
    if not group_id or 'groups' not in battle_data or group_id not in battle_data['groups']:
        return jsonify({'ok': False, 'error': 'Группа не найдена'})

    group = battle_data['groups'][group_id]
    if group['created_by'] != user_id:
        return jsonify({'ok': False, 'error': 'Вы можете расформировать только свои группы'})

    my_ships = battle_data['positions'].get(str(user_id), [])
    for ship in my_ships:
        if ship.get('group_id') == group_id:
            del ship['group_id']
    del battle_data['groups'][group_id]

    battle.positions = json.dumps(battle_data)
    battle.save()
    return jsonify({'ok': True, 'message': 'Группа расформирована', 'battle': battle_data})


@app.route('/battle/move/<int:game_id>', methods=['POST'])
def battle_move(game_id: int) -> Any:
    if 'user_id' not in session:
        return jsonify({'ok': False, 'error': 'Не авторизован'})
    user_id = session['user_id']

    ok, resp = check_game_timers(game_id, user_id)
    if not ok:
        return jsonify(resp)

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ok': False, 'error': 'Игра не найдена'})

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    if battle.current_turn_player_id != user_id:
        return jsonify({'ok': False, 'error': 'Не ваш ход'})

    if battle.status not in ['TURN_P1', 'TURN_P2']:
        return jsonify({'ok': False, 'error': 'Неверная фаза игры'})

    if is_game_paused(game_id):
        return jsonify({'ok': False, 'error': 'Игра на паузе'})

    battle_data = json.loads(battle.positions)
    data = request.get_json()

    if data.get('end_turn'):
        opponent_id = get_opponent_id(game, user_id)
        next_turn_player_id = opponent_id
        next_status = 'TURN_P2' if next_turn_player_id == game.player2_id else 'TURN_P1'
        next_move_start_time = int(time.time())

        battle.current_turn_player_id = next_turn_player_id
        battle.move_start_time = next_move_start_time
        battle.status = next_status

        battle_data['current_turn'] = next_turn_player_id
        battle_data['status'] = next_status
        battle_data['move_start_time'] = next_move_start_time

        battle.positions = json.dumps(battle_data)
        battle.save()

        timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
        if timer:
            timer.current_turn_player_id = next_turn_player_id
            timer.current_turn_start_time = next_move_start_time
            timer.save()

        return jsonify({'ok': True, 'battle': battle_data})

    # Пока идёт пошаговый бой по правилу "Покера" — запрещаем любые обычные действия.
    # Разрешены только /battle/combat_action.
    if battle_data.get('pending_combat'):
        return jsonify({'ok': False, 'error': 'Идёт бой (Покер). Завершите бой действиями "Показать ещё" или "Стоп".'})

    if 'torpedo_shot' in data:
        shot = data.get('torpedo_shot') or {}
        tk_id = shot.get('tk_id')
        t_id = shot.get('t_id')
        target = shot.get('target')
        logger.info(f"🚀 Torpedo Shot Attempt: tk_id={tk_id}, t_id={t_id}, target={target}")
        if tk_id is None or t_id is None or not target:
            logger.warning("❌ Torpedo Shot: Missing data")
            return jsonify({'ok': False, 'error': 'Некорректные данные торпедного выстрела'})

        if not (isinstance(target, (list, tuple)) and len(target) == 2):
            return jsonify({'ok': False, 'error': 'Некорректная цель торпеды'})
        try:
            target_x = int(target[0])
            target_y = int(target[1])
        except Exception:
            return jsonify({'ok': False, 'error': 'Некорректная цель торпеды'})

        try:
            tk_id = int(tk_id)
            t_id = int(t_id)
        except Exception:
            return jsonify({'ok': False, 'error': 'Некорректные ID торпеды/катера'})

        my_ships = battle_data['positions'].get(str(user_id), [])
        tk_ship = next((s for s in my_ships if s.get('id') == tk_id and s.get('alive', True)), None)
        t_ship = next((s for s in my_ships if s.get('id') == t_id and s.get('alive', True)), None)

        if not tk_ship or tk_ship.get('type') != 'ТК':
            logger.warning(f"❌ Torpedo Shot: TK ship not found or wrong type (id={tk_id})")
            return jsonify({'ok': False, 'error': 'Торпедный катер не найден'})
        if not t_ship or t_ship.get('type') != 'Т':
            logger.warning(f"❌ Torpedo Shot: Torpedo ship not found or wrong type (id={t_id})")
            return jsonify({'ok': False, 'error': 'Торпеда не найдена'})

        # Торпеда должна быть рядом со своим торпедным катером (радиус 1, включая диагональ).
        # Направление "вперёд" для выстрела задаётся вектором от ТК к торпеде.
        dx0 = abs(t_ship.get('x') - tk_ship.get('x'))
        dy0 = abs(t_ship.get('y') - tk_ship.get('y'))
        if max(dx0, dy0) != 1 or (dx0 == 0 and dy0 == 0):
            logger.warning(f"❌ Torpedo Shot: Torpedo not near TK. T({t_ship['x']},{t_ship['y']}) TK({tk_ship['x']},{tk_ship['y']})")
            return jsonify({'ok': False, 'error': 'Торпеда должна стоять рядом с торпедным катером'})

        if not (0 <= target_x < 14 and 0 <= target_y < 15):
            return jsonify({'ok': False, 'error': 'Цель вне поля'})
        opponent_id = get_opponent_id(game, user_id)
        opponent_ships = battle_data['positions'].get(str(opponent_id), [])

        destroyed_enemy = None
        enemy_cells = {(s.get('x'), s.get('y')) for s in opponent_ships if s.get('alive', True)}
        my_cells = {(s.get('x'), s.get('y')) for s in my_ships if s.get('alive', True)}
        occupied_cells = my_cells | enemy_cells

        # Направление "вперёд" = от ТК к Т.
        fdx = t_ship['x'] - tk_ship['x']
        fdy = t_ship['y'] - tk_ship['y']
        
        # Нормализуем fdx, fdy
        if fdx != 0:
            fdx = 1 if fdx > 0 else -1
        if fdy != 0:
            fdy = 1 if fdy > 0 else -1
        
        # Перпендикуляр (ldx, ldy) для "клиновидного" расширения
        ldx, ldy = -fdy, fdx

        def _get_shot_zone():
            res = set()
            tx, ty = t_ship['x'], t_ship['y']
            # d=1: 3 клетки
            for s in (-1, 0, 1):
                res.add((tx + fdx * 1 + ldx * s, ty + fdy * 1 + ldy * s))
            # d=2: 3 клетки
            for s in (-1, 0, 1):
                res.add((tx + fdx * 2 + ldx * s, ty + fdy * 2 + ldy * s))
            # d=3: только центр
            res.add((tx + fdx * 3, ty + fdy * 3))
            return {(x, y) for (x, y) in res if 0 <= x < 14 and 0 <= y < 15}

        allowed_zone = _get_shot_zone()
        if (target_x, target_y) not in allowed_zone:
            logger.warning(f"❌ Torpedo Shot: Target {target_x},{target_y} not in allowed zone")
            return jsonify({'ok': False, 'error': 'Цель не входит в зону торпедного выстрела'})

        # Блокировка путей
        rel_x = target_x - t_ship['x']
        rel_y = target_y - t_ship['y']
        
        target_d = None
        target_s = None
        for d in (1, 2, 3):
            for s in (-1, 0, 1):
                if rel_x == fdx * d + ldx * s and rel_y == fdy * d + ldy * s:
                    target_d = d
                    target_s = s
                    break
            if target_d: break

        # Блокировка по центру
        if target_s == 0:
            if target_d >= 2:
                bx, by = t_ship['x'] + fdx * 1, t_ship['y'] + fdy * 1
                if (bx, by) in occupied_cells:
                    logger.warning(f"❌ Torpedo Shot: Path blocked at d=1 ({bx},{by})")
                    return jsonify({'ok': False, 'error': 'Торпеда не может атаковать через препятствия'})
            if target_d >= 3:
                bx, by = t_ship['x'] + fdx * 2, t_ship['y'] + fdy * 2
                if (bx, by) in occupied_cells:
                    logger.warning(f"❌ Torpedo Shot: Path blocked at d=2 ({bx},{by})")
                    return jsonify({'ok': False, 'error': 'Торпеда не может атаковать через препятствия'})
        # Блокировка боковых клеток
        elif target_d == 2:
            # Если в центре d=2 враг, боковые d=2 недоступны
            if (t_ship['x'] + fdx * 2, t_ship['y'] + fdy * 2) in enemy_cells:
                logger.warning("❌ Torpedo Shot: Side cell blocked by enemy in center at d=2")
                return jsonify({'ok': False, 'error': 'Боковые клетки на d=2 недоступны, если в центре враг'})
            
            bx, by = t_ship['x'] + fdx * 1 + ldx * target_s, t_ship['y'] + fdy * 1 + ldy * target_s
            if (bx, by) in occupied_cells:
                logger.warning(f"❌ Torpedo Shot: Path blocked at side d=1 ({bx},{by})")
                return jsonify({'ok': False, 'error': 'Торпеда не может атаковать через препятствия'})

        if (target_x, target_y) in enemy_cells:
            # Находим корабль в общем списке всех позиций, чтобы пометить его как уничтоженный для обоих игроков
            found_hit = False
            for pid_str in battle_data.get('positions', {}):
                ships_list = battle_data['positions'][pid_str]
                for s in ships_list:
                    if s.get('alive', True) and s.get('x') == target_x and s.get('y') == target_y:
                        s['alive'] = False
                        s['revealed'] = True
                        destroyed_enemy = {'type': s.get('type'), 'x': target_x, 'y': target_y}
                        found_hit = True
                        break
                if found_hit:
                    break
        
        # Торпеда одноразовая
        t_ship['alive'] = False

        winner_id = check_victory(battle_data, game)
        if winner_id is not None:
            battle.status = 'finished'
            game.status = 'finished'
            game.save()
            battle_data['status'] = 'finished'
            battle_data['winner_id'] = winner_id
            battle.positions = json.dumps(battle_data)
            battle.save()
            return jsonify({
                'ok': True, 
                'victory': winner_id != -1, 
                'draw': winner_id == -1, 
                'winner_id': winner_id, 
                'battle': battle_data,
                'torpedo_shot_result': {'destroyed_enemy': destroyed_enemy}
            })

        # Передача хода оппоненту
        opponent_id = get_opponent_id(game, user_id)
        next_turn_player_id = opponent_id
        next_status = 'TURN_P2' if next_turn_player_id == game.player2_id else 'TURN_P1'
        next_move_start_time = int(time.time())

        battle.current_turn_player_id = next_turn_player_id
        battle.move_start_time = next_move_start_time
        battle.status = next_status
        battle_data['current_turn'] = next_turn_player_id
        battle_data['status'] = next_status
        battle_data['move_start_time'] = next_move_start_time

        logger.info(f"✅ Torpedo Shot Success: target={target_x},{target_y}, destroyed={destroyed_enemy}")

        battle.positions = json.dumps(battle_data)
        battle.save()

        timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
        if timer:
            timer.current_turn_player_id = next_turn_player_id
            timer.current_turn_start_time = next_move_start_time
            timer.save()

        return jsonify({
            'ok': True,
            'battle': battle_data,
            'torpedo_shot_result': {'destroyed_enemy': destroyed_enemy}
        })

    if 'air_attack' in data:
        payload = data.get('air_attack') or {}
        a_id = payload.get('a_id')
        s_id = payload.get('s_id')
        direction = payload.get('direction')
        if not a_id or not s_id or not direction:
            return jsonify({'ok': False, 'error': 'Некорректные данные воздушной атаки'})

        my_ships = battle_data['positions'].get(str(user_id), [])
        aircraft_carrier = next((s for s in my_ships if s.get('id') == a_id and s.get('alive', True)), None)
        aircraft = next((s for s in my_ships if s.get('id') == s_id and s.get('alive', True)), None)
        if not aircraft_carrier or aircraft_carrier.get('type') != 'А':
            return jsonify({'ok': False, 'error': 'Авианосец не найден'})
        if not aircraft or aircraft.get('type') != 'С':
            return jsonify({'ok': False, 'error': 'Самолет не найден'})

        # Самолет должен быть рядом с авианосцем
        dx0 = abs(aircraft_carrier['x'] - aircraft['x'])
        dy0 = abs(aircraft_carrier['y'] - aircraft['y'])
        if max(dx0, dy0) != 1 or (dx0 == 0 and dy0 == 0):
            return jsonify({'ok': False, 'error': 'Самолет должен быть рядом с авианосцем'})

        # Определяем сторону игрока
        my_ships_y_values = [s.get('y', 0) for s in my_ships if s.get('alive', True)]
        avg_y = sum(my_ships_y_values) / len(my_ships_y_values) if my_ships_y_values else 7
        if avg_y < 7:
            # Player 1: вперед вниз
            if direction != 'S':
                return jsonify({'ok': False, 'error': 'Самолет атакует только вперед'})
            fdx, fdy = 0, 1
            # Самолет должен стоять впереди авианосца (ниже него)
            if not (aircraft['x'] == aircraft_carrier['x'] and aircraft['y'] > aircraft_carrier['y']):
                return jsonify({'ok': False, 'error': 'Самолет должен стоять впереди авианосца'})
        else:
            # Player 2: вперед вверх  
            if direction != 'N':
                return jsonify({'ok': False, 'error': 'Самолет атакует только вперед'})
            fdx, fdy = 0, -1
            # Самолет должен стоять впереди авианосца (выше него)
            if not (aircraft['x'] == aircraft_carrier['x'] and aircraft['y'] < aircraft_carrier['y']):
                return jsonify({'ok': False, 'error': 'Самолет должен стоять впереди авианосца'})

        # Сносим все, что находится на 5 клетках вперед
        destroyed = []
        ax, ay = aircraft['x'], aircraft['y']
        for step in range(1, 6):
            tx = ax + fdx * step
            ty = ay + fdy * step
            if not (0 <= tx < 14 and 0 <= ty < 15):
                break
            for pid, ships in battle_data.get('positions', {}).items():
                for s in ships:
                    if not s.get('alive', True):
                        continue
                    if s.get('x') == tx and s.get('y') == ty:
                        s['alive'] = False
                        if str(pid) != str(user_id):
                            s['revealed'] = True
                        destroyed.append({'type': s.get('type'), 'x': tx, 'y': ty})
        
        # Самолет одноразовый - исчезает после выстрела (как торпеда)
        aircraft['alive'] = False
        aircraft['revealed'] = True

        winner_id = check_victory(battle_data, game)
        if winner_id is not None:
            battle.status = 'finished'
            game.status = 'finished'
            game.save()
            battle_data['status'] = 'finished'
            battle_data['winner_id'] = winner_id
            battle.positions = json.dumps(battle_data)
            battle.save()
            return jsonify({
                'ok': True, 
                'victory': winner_id != -1, 
                'draw': winner_id == -1, 
                'winner_id': winner_id, 
                'battle': battle_data,
                'air_attack_result': {
                    'destroyed_enemies': destroyed
                }
            })

        opponent_id = get_opponent_id(game, user_id)
        next_turn_player_id = opponent_id
        next_status = 'TURN_P2' if next_turn_player_id == game.player2_id else 'TURN_P1'
        next_move_start_time = int(time.time())
        battle.current_turn_player_id = next_turn_player_id
        battle.move_start_time = next_move_start_time
        battle.status = next_status
        battle_data['current_turn'] = next_turn_player_id
        battle_data['status'] = next_status
        battle_data['move_start_time'] = next_move_start_time
        battle.positions = json.dumps(battle_data)
        battle.save()

        timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
        if timer:
            timer.current_turn_player_id = next_turn_player_id
            timer.current_turn_start_time = next_move_start_time
            timer.save()

        return jsonify({
            'ok': True,
            'battle': battle_data,
            'air_attack_result': {
                'destroyed_enemies': destroyed
            }
        })

    if 'move' in data:
        move_data = data['move']
        new_x, new_y = move_data['to']
        try:
            new_x = int(new_x)
            new_y = int(new_y)
        except Exception:
            return jsonify({'ok': False, 'error': 'Некорректные координаты'})

        if not (0 <= new_x < 14 and 0 <= new_y < 15):
            return jsonify({'ok': False, 'error': 'Клетка вне поля'})

        my_ships = battle_data['positions'].get(str(user_id), [])
        ship = None
        ship_id = move_data.get('ship_id')
        if ship_id is not None:
            try:
                ship_id = int(ship_id)
            except Exception:
                pass
            ship = next((s for s in my_ships if s.get('id') == ship_id), None)
        else:
            idx = move_data.get('idx')
            if isinstance(idx, int) and 0 <= idx < len(my_ships):
                ship = my_ships[idx]

        if not ship:
            return jsonify({'ok': False, 'error': 'Корабль не найден'})
        if not is_movable(ship, battle_data, user_id):
            return jsonify({'ok': False, 'error': 'Эта фишка не может двигаться'})

        # Особые правила орбитальных спец-юнитов: должны оставаться рядом со СВОИМ носителем.
        # Важно: если на поле может быть несколько носителей, выбираем носитель рядом с текущей позицией спец-юнита.
        if ship.get('type') in ('Т', 'С', 'М'):
            carrier_map = {'Т': 'ТК', 'С': 'А', 'М': 'ЭС'}
            carrier_type = carrier_map.get(ship.get('type'))
            cur_x = ship.get('x')
            cur_y = ship.get('y')
            carrier = next((s for s in my_ships
                           if s.get('alive', True)
                           and s.get('type') == carrier_type
                           and max(abs(cur_x - s.get('x')), abs(cur_y - s.get('y'))) == 1), None)
            if carrier:
                dx = abs(new_x - carrier.get('x'))
                dy = abs(new_y - carrier.get('y'))
                if max(dx, dy) > 1:
                    return jsonify({'ok': False, 'error': 'Спец-юнит должен оставаться рядом с носителем (радиус 1)'})
                # (dx==0 and dy==0) означает что спец-юнит встает на клетку носителя, что запрещено общим правилом ниже

        own_ship_on_cell = next((s for s in my_ships
                                if s is not ship
                                and s.get('alive', True)
                                and s.get('x') == new_x and s.get('y') == new_y), None)
        if own_ship_on_cell:
            return jsonify({'ok': False, 'error': 'Нельзя ходить на занятую клетку (ваш корабль)'}), 400

        old_x, old_y = ship['x'], ship['y']
        dx_step = abs(new_x - old_x)
        dy_step = abs(new_y - old_y)
        is_special_orbit_unit = ship.get('type') in ('Т', 'С', 'М')
        distance = abs(new_x - old_x) + abs(new_y - old_y)

        if ship['type'] == 'ТК':
            if distance not in (1, 2):
                return jsonify({'ok': False, 'error': 'ТК может ходить на 1-2 клетки'})
        else:
            if is_special_orbit_unit:
                if max(dx_step, dy_step) != 1 or (dx_step == 0 and dy_step == 0):
                    return jsonify({'ok': False, 'error': 'Можно ходить только на 1 клетку'})
            else:
                if distance != 1:
                    return jsonify({'ok': False, 'error': 'Можно ходить только на 1 клетку'})

        if not is_special_orbit_unit:
            if not (new_x == old_x or new_y == old_y):
                return jsonify({'ok': False, 'error': 'Ход только по вертикали/горизонтали'})

        # Спец-юниты (торпеда/самолёт/мина) должны оставаться рядом с носителем (включая диагональ)
        if ship.get('type') in ('Т', 'С', 'М'):
            carrier_type_map = {'Т': 'ТК', 'С': 'А', 'М': 'ЭС'}
            carrier_type = carrier_type_map.get(ship.get('type'))
            if carrier_type:
                temp_ship = dict(ship)
                temp_ship['x'] = new_x
                temp_ship['y'] = new_y
                if not _is_near_carrier(battle_data, user_id, temp_ship, carrier_type):
                    return jsonify({'ok': False, 'error': 'Спец-юнит должен оставаться рядом с носителем (включая диагональ)'})
                
                # ДОПОЛНИТЕЛЬНОЕ ПРАВИЛО ДЛЯ ОРБИТАЛЬНЫХ ЮНИТОВ (Т/С/М):
                # Ход только на соседнюю позицию по кольцу 8 клеток вокруг носителя (без прыжков).
                if ship.get('type') in ('Т', 'С', 'М'):
                    carrier = next((s for s in my_ships
                                   if s.get('alive', True)
                                   and s.get('type') == carrier_type
                                   and max(abs(old_x - s.get('x')), abs(old_y - s.get('y'))) == 1), None)
                    if not carrier:
                        return jsonify({'ok': False, 'error': 'Носитель не найден рядом со спец-юнитом'})

                    ring = [
                        (-1, -1), (0, -1), (1, -1),
                        (1, 0),
                        (1, 1), (0, 1), (-1, 1),
                        (-1, 0)
                    ]

                    cur_dx = old_x - carrier.get('x')
                    cur_dy = old_y - carrier.get('y')
                    try:
                        cur_idx = ring.index((cur_dx, cur_dy))
                    except ValueError:
                        return jsonify({'ok': False, 'error': 'Спец-юнит должен находиться на кольце вокруг носителя'})

                    next_dx = new_x - carrier.get('x')
                    next_dy = new_y - carrier.get('y')
                    try:
                        next_idx = ring.index((next_dx, next_dy))
                    except ValueError:
                        return jsonify({'ok': False, 'error': 'Спец-юнит должен находиться на кольце вокруг носителя'})

                    left_idx = (cur_idx - 1) % 8
                    right_idx = (cur_idx + 1) % 8
                    if next_idx not in (left_idx, right_idx):
                        return jsonify({'ok': False, 'error': 'Прыжки по кольцу запрещены'})
                    
                    # 3. Проверка "строго впереди" (относительно стороны игрока)
                    # Торпеда может ходить по кругу вокруг ТК (все 8 клеток).
                    # Ограничение "строго впереди" удалено по просьбе пользователя.
                    pass

        ship['x'], ship['y'] = new_x, new_y

        opponent_id = get_opponent_id(game, user_id)
        opponent_ships = battle_data['positions'].get(str(opponent_id), [])
        enemy_ship = next((s for s in opponent_ships if s.get('alive', True) and s['x'] == new_x and s['y'] == new_y), None)

        if enemy_ship:
            # Возвращаем корабль назад - ход на клетку врага запрещен
            ship['x'], ship['y'] = old_x, old_y
            return jsonify({'ok': False, 'error': 'Нельзя ходить на клетку с врагом. Подойдите вплотную и используйте отдельное действие атаки.'})

        # АТОМНАЯ БОМБА (АБ): взрывается как обычная атака (выбор после хода)
        # Убрано автоматическое срабатывание при приближении.

        # Проверяем, есть ли враг в соседней клетке после хода (лицом к лицу)
        # Атака после хода разрешена ТОЛЬКО "вперед" относительно стороны игрока.
        # Player 1 (сверху): вперед = вниз (dy = 1)
        # Player 2 (снизу): вперед = вверх (dy = -1)
        adjacent_enemies = []
        
        is_p1 = (user_id == game.player1_id)
        forward_dy = 1 if is_p1 else -1

        for enemy in opponent_ships:
            if not enemy.get('alive', True):
                continue
            
            ex, ey = enemy['x'], enemy['y']
            dx = ex - new_x
            dy = ey - new_y
            
            # Враг должен быть вплотную (дистанция 1)
            if abs(dx) + abs(dy) == 1:
                # ПРОВЕРКА "В ЛОБ": Враг должен находиться СВЕРХУ или СНИЗУ в зависимости от игрока
                # Мы игнорируем вектор движения dx/dy и смотрим только на ориентацию поля
                if dy == forward_dy and dx == 0:
                    adjacent_enemies.append(enemy)
                else:
                    logger.debug(f"Enemy at ({ex},{ey}) ignored because it's side/back (player: {'P1' if is_p1 else 'P2'}, dy: {dy})")

        # Если есть соседние враги — даём возможность атаковать
        can_attack_adjacent = len(adjacent_enemies) > 0

        next_turn_player_id = opponent_id if not can_attack_adjacent else user_id
        next_status = 'TURN_P2' if next_turn_player_id == game.player2_id else 'TURN_P1'
        next_move_start_time = int(time.time())

        battle.current_turn_player_id = next_turn_player_id
        battle.move_start_time = next_move_start_time
        battle.status = next_status

        battle_data['current_turn'] = next_turn_player_id
        battle_data['status'] = next_status
        battle_data['move_start_time'] = next_move_start_time

        # Reform groups after move based on new positions
        try:
            groups_changed = recompute_auto_groups_for_user(battle_data, user_id)
            if opponent_id is not None:
                groups_changed = recompute_auto_groups_for_user(battle_data, opponent_id) or groups_changed
        except Exception:
            logger.exception('Auto group recompute failed after move')

        battle.positions = json.dumps(battle_data)
        battle.save()

        timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
        if timer:
            timer.current_turn_player_id = next_turn_player_id
            timer.current_turn_start_time = next_move_start_time
            timer.save()

        return jsonify({
            'ok': True,
            'battle': battle_data,
            'can_attack_adjacent': can_attack_adjacent,
            'adjacent_enemies': [{'type': e['type'], 'x': e['x'], 'y': e['y']} for e in adjacent_enemies] if can_attack_adjacent else []
        })

    if 'attack' in data:
        # Перед атакой очищаем мёртвых кораблей из групп
        try:
            cleanup_dead_ships_from_groups(battle_data, user_id)
        except Exception:
            logger.exception('Cleanup groups failed')

        attack_data = data['attack']
        attacker_ship_id = attack_data.get('attacker_ship_id')
        target_x, target_y = attack_data.get('x'), attack_data.get('y')

        if attacker_ship_id is None:
            return jsonify({'ok': False, 'error': 'Не указан атакующий корабль'})

        try:
            attacker_ship_id = int(attacker_ship_id)
        except Exception:
            return jsonify({'ok': False, 'error': 'Некорректный attacker_ship_id'})

        if target_x is None or target_y is None:
            return jsonify({'ok': False, 'error': 'Не указана цель атаки'})

        try:
            target_x = int(target_x)
            target_y = int(target_y)
        except Exception:
            return jsonify({'ok': False, 'error': 'Некорректные координаты цели'})
        opponent_id = get_opponent_id(game, user_id)
        opponent_ships = battle_data['positions'].get(str(opponent_id), [])

        target_ship = next((s for s in opponent_ships if s.get('alive', True) and s['x'] == target_x and s['y'] == target_y), None)

        if not target_ship:
            return jsonify({'ok': False, 'error': 'На цели нет фишки противника'})

        my_ships = battle_data['positions'].get(str(user_id), [])
        attacker = next((s for s in my_ships if s.get('alive', True) and s.get('id') == attacker_ship_id), None)
        if not attacker:
            return jsonify({'ok': False, 'error': 'Атакующий корабль не найден'})

        # Атака обычно только "лицом к лицу": цель должна быть в соседней клетке.
        # ОГРАНИЧЕНИЕ: Атаковать можно ТОЛЬКО ВПЕРЕД относительно стороны игрока.
        # Player 1 (сверху): вперед = вниз (target_y > ay)
        # Player 2 (снизу): вперед = вверх (target_y < ay)
        is_p1 = (user_id == game.player1_id)
        ax = attacker.get('x', -999)
        ay = attacker.get('y', -999)
        
        dx = target_x - ax
        dy = target_y - ay
        
        # Проверяем, что атака идет строго вперед (по вертикали в сторону противника)
        # Для P1: dy должно быть > 0 (вниз), dx должно быть 0
        # Для P2: dy должно быть < 0 (вверх), dx должно быть 0
        is_forward = False
        if is_p1:
            if dy > 0 and dx == 0:
                is_forward = True
        else:
            if dy < 0 and dx == 0:
                is_forward = True
                
        if not is_forward:
            return jsonify({'ok': False, 'error': 'Атаковать можно только вперед!'})

        dist = abs(dx) + abs(dy)

        if dist != 1:
            allow_dist2 = False
            if dist == 2 and (ax == target_x or ay == target_y):
                mid_x = ax if ax == target_x else int((ax + target_x) / 2)
                mid_y = ay if ay == target_y else int((ay + target_y) / 2)

                occupied = False
                for pid, ships in battle_data.get('positions', {}).items():
                    for s in ships:
                        if not s.get('alive', True):
                            continue
                        if s.get('x') == mid_x and s.get('y') == mid_y:
                            occupied = True
                            break
                    if occupied:
                        break

                allow_dist2 = not occupied

            if not allow_dist2:
                return jsonify({'ok': False, 'error': 'Атака возможна только лицом к лицу (соседняя клетка) или на 2 клетки по прямой при пустой промежуточной клетке'})

        attacker_type = attacker.get('type', 'unknown')
        defender_type = target_ship.get('type', 'unknown')

        # ОЧИСТКА ГРУПП: только удаляем мёртвые корабли из групп, НЕ переформируем
        # Группы остаются в том виде как их создал игрок
        cleanup_dead_ships_from_groups(battle_data, user_id)
        cleanup_dead_ships_from_groups(battle_data, opponent_id)

        # Если корабли объединены в группы — бой идёт силами групп (сумма сил)
        attacker_group_id = attacker.get('group_id')
        defender_group_id = target_ship.get('group_id')

        attacker_entities = [attacker]
        defender_entities = [target_ship]
        attacker_strength = get_ship_strength(attacker_type)
        defender_strength = get_ship_strength(defender_type)

        battle_result: Dict[str, Any] = {'defender_loses_turn': False}

        # ВАЖНО: Получаем корабли групп, убедившись что из правильного игрока
        if attacker_group_id:
            attacker_entities = _get_group_ships(battle_data, user_id, attacker_group_id)
            if not attacker_entities:
                return jsonify({'ok': False, 'error': 'Группа атакующего не найдена или пуста'})
            attacker_strength = _compute_group_strength(attacker_entities)

        if defender_group_id:
            defender_entities = _get_group_ships(battle_data, opponent_id, defender_group_id)
            if not defender_entities:
                return jsonify({'ok': False, 'error': 'Группа защитника не найдена или пуста'})
            defender_strength = _compute_group_strength(defender_entities)

        # Группы не включают спец-типы, поэтому спец-правила применяем только когда обе стороны одиночные
        # (мины/торпеды/АБ/подлодки и т.п. не должны быть в группе).
        if len(attacker_entities) == 1 and len(defender_entities) == 1:
            # При одиночной атаке атакующий показывает свою фишку (по правилам игры).
            # Целевая фишка защитника тоже раскрывается (защитник показал, что было атаковано),
            # КРОМЕ БАЗ (ВМБ, АБ): сам факт атаки на базу НЕ раскрывает её модель/тип.
            # Атака по объекту и раскрытие объекта — разные вещи.
            attacker_entities[0]['revealed'] = True
            if defender_type not in ('ВМБ', 'АБ'):
                defender_entities[0]['revealed'] = True

            if defender_type == 'М' or attacker_type == 'М':
                # МИНА (М) — не атомная бомба.
                # Правило: при атаке мины любым кораблём кроме тральщика (ТР)
                # взрывается только атакующий корабль и мина.
                # Если мину атакует тральщик (ТР) — уничтожается только мина.
                if defender_type == 'М' and attacker_type == 'ТР':
                    defender_entities[0]['alive'] = False
                    battle_result = {
                        'attacker_destroyed': False,
                        'defender_destroyed': True,
                        'attacker_loses_turn': False,
                        'defender_loses_turn': False,
                    }
                else:
                    attacker_entities[0]['alive'] = False
                    defender_entities[0]['alive'] = False
                    battle_result = {
                        'attacker_destroyed': True,
                        'defender_destroyed': True,
                        'attacker_loses_turn': False,
                        'defender_loses_turn': False,
                    }
            else:
                defender_in_special_launch_position = False
                if defender_type == 'Т':
                    defender_in_special_launch_position = _is_special_unit_attack_position(
                        target_ship, battle_data, opponent_id, 'ТК', game)
                elif defender_type == 'С':
                    defender_in_special_launch_position = _is_special_unit_attack_position(
                        target_ship, battle_data, opponent_id, 'А', game)

                if defender_in_special_launch_position:
                    attacker_entities[0]['alive'] = False
                    defender_entities[0]['alive'] = False
                    battle_result = {
                        'attacker_destroyed': True,
                        'defender_destroyed': True,
                        'attacker_loses_turn': False,
                    }
                else:
                    battle_result = resolve_battle(attacker_type, defender_type)
                    if battle_result.get('special_explosion'):
                        apply_ab_explosion(battle_data, target_x, target_y)
                    else:
                        if battle_result.get('attacker_destroyed'):
                            attacker_entities[0]['alive'] = False
                        if battle_result.get('defender_destroyed'):
                            defender_entities[0]['alive'] = False
        else:
            # Групповой бой по правилу "Покера" делаем пошаговым процессом (онлайн):
            # создаём pending_combat и дальше стороны раскрывают силу через /battle/combat_action.
            a_ordered = attacker_entities
            d_ordered = defender_entities
            if attacker_group_id:
                a_ordered = _order_group_ships_for_poker(battle_data, attacker_group_id, attacker_entities)
                # ГАРАНТИРУЕМ, что attacker первый в списке (для правильного раскрытия)
                # Переставляем attacker на первое место если его там нет
                attacker_id = attacker.get('id')
                attacker_index = next((i for i, s in enumerate(a_ordered) if s.get('id') == attacker_id), None)
                if attacker_index is not None and attacker_index != 0:
                    a_ordered[0], a_ordered[attacker_index] = a_ordered[attacker_index], a_ordered[0]
                if target_ship and len(a_ordered) > 1:
                    a_ordered = [a_ordered[0]] + _sort_ships_by_distance_to_ship(a_ordered[1:], target_ship)
            else:
                a_ordered = sorted(attacker_entities, key=lambda s: int(s.get('id', 0)))
            if defender_group_id:
                d_ordered = _order_group_ships_for_poker(battle_data, defender_group_id, defender_entities)
            else:
                d_ordered = sorted(defender_entities, key=lambda s: int(s.get('id', 0)))

            # Определяем, на какой позиции в d_ordered находится target_ship
            # Это нужно, чтобы правильно установить defender_revealed_n
            target_ship_id = target_ship.get('id') if target_ship else None
            target_index_in_defender = 0
            for i, s in enumerate(d_ordered):
                if s.get('id') == target_ship_id:
                    target_index_in_defender = i
                    break
            
            # Если target_ship не на первом месте и он в группе, переставляем его на первое место
            # (чтобы он был первым раскрытым для защитника)
            if target_index_in_defender != 0 and defender_group_id:
                d_ordered[0], d_ordered[target_index_in_defender] = d_ordered[target_index_in_defender], d_ordered[0]
                target_index_in_defender = 0
            if defender_group_id and target_ship and len(d_ordered) > 1:
                d_ordered = [d_ordered[0]] + _sort_ships_by_distance_to_ship(d_ordered[1:], attacker)

            # Detect T-shape branching for defender: 
            # Найти ВСЕ примыкающие фишки того же цвета (включая те, что не в группе)
            # Это позволяет игроку выбирать любые 2 из 3+ соседних фишек для формирования группы
            defender_hidden_ids = []
            d_first = d_ordered[0] if d_ordered else None
            if d_first:
                # Находим ВСЕ живые фишки защитника того же цвета, 
                # примыкающие к ЛЮБОЙ фишке в d_ordered (включая те, что уже в группе и те, что нет)
                target_color = get_ship_color(d_first.get('type', ''))
                all_defender_ships = battle_data.get('positions', {}).get(str(opponent_id), []) or []
                
                # Собираем позиции всех кораблей уже в d_ordered
                d_ordered_positions = set((s.get('x'), s.get('y')) for s in d_ordered)
                
                extra_same_color_adjacent = []
                for s in all_defender_ships:
                    if not s.get('alive', True):
                        continue
                    if s.get('type') in INDIVIDUAL_TYPES:
                        continue
                    if get_ship_color(s.get('type')) != target_color:
                        continue
                    # Примыкает к ЛЮБОЙ фишке из d_ordered?
                    for d_ship in d_ordered:
                        if abs(s.get('x', -99) - d_ship.get('x', -99)) + abs(s.get('y', -99) - d_ship.get('y', -99)) == 1:
                            extra_same_color_adjacent.append(s)
                            break
                
                # Убираем дубликаты с уже имеющимися в d_ordered
                existing_ids = set(s.get('id') for s in d_ordered)
                extra_ids = []
                for s in extra_same_color_adjacent:
                    if s.get('id') not in existing_ids:
                        extra_ids.append(s.get('id'))
                        d_ordered.append(s)
                        existing_ids.add(s.get('id'))
                
                if extra_ids:
                    # ВСЕ скрытые фишки (после target_ship = d_ordered[0]) - это опции для ветвления
                    d_hidden = d_ordered[1:] if len(d_ordered) > 1 else []
                    if len(d_hidden) >= 3:
                        defender_hidden_ids = [s.get('id') for s in d_hidden]
                        logger.info(f"T-shape branching detected for defender: {defender_hidden_ids}")
                    elif len(d_hidden) >= 2:
                        # Если избыточных меньше 3, но всё равно есть выбор - тоже ветвление
                        defender_hidden_ids = [s.get('id') for s in d_hidden]
                        logger.info(f"Branching with {len(d_hidden)} hidden ships: {defender_hidden_ids}")

            # Detect T-shape branching for attacker (same logic as defender)
            # Найти ВСЕ примыкающие фишки того же цвета для атакующего
            attacker_hidden_ids = []
            a_first = a_ordered[0] if a_ordered else None
            if a_first:
                # Находим ВСЕ живые фишки атакующего того же цвета, 
                # примыкающие к ЛЮБОЙ фишке в a_ordered
                target_color = get_ship_color(a_first.get('type', ''))
                all_attacker_ships = battle_data.get('positions', {}).get(str(user_id), []) or []
                
                extra_same_color_adjacent = []
                for s in all_attacker_ships:
                    if not s.get('alive', True):
                        continue
                    if s.get('type') in INDIVIDUAL_TYPES:
                        continue
                    if get_ship_color(s.get('type')) != target_color:
                        continue
                    # Примыкает к ЛЮБОЙ фишке из a_ordered?
                    for a_ship in a_ordered:
                        if abs(s.get('x', -99) - a_ship.get('x', -99)) + abs(s.get('y', -99) - a_ship.get('y', -99)) == 1:
                            extra_same_color_adjacent.append(s)
                            break
                
                # Убираем дубликаты с уже имеющимися в a_ordered
                existing_ids = set(s.get('id') for s in a_ordered)
                extra_ids = []
                for s in extra_same_color_adjacent:
                    if s.get('id') not in existing_ids:
                        extra_ids.append(s.get('id'))
                        a_ordered.append(s)
                        existing_ids.add(s.get('id'))
                
                if extra_ids:
                    # ВСЕ скрытые фишки (после первой раскрытой = a_ordered[0]) - это опции для ветвления
                    a_hidden = a_ordered[1:] if len(a_ordered) > 1 else []
                    if len(a_hidden) >= 2:
                        attacker_hidden_ids = [s.get('id') for s in a_hidden]
                        logger.info(f"Branching detected for attacker: {attacker_hidden_ids}")

            battle_data['pending_combat'] = {
                'attacker_player_id': user_id,
                'defender_player_id': opponent_id,
                'attacker_group_id': attacker_group_id,
                'defender_group_id': defender_group_id,
                'attacker_ship_ids': [s.get('id') for s in a_ordered if s.get('id') is not None],
                'defender_ship_ids': [s.get('id') for s in d_ordered if s.get('id') is not None],
                'attacker_revealed_n': 1,
                # target_ship уже раскрыт (на первом месте), поэтому defender_revealed_n = 1
                'defender_revealed_n': 1,
                'attacker_revealed_ids': [a_ordered[0].get('id')] if a_ordered else [],
                'defender_revealed_ids': [d_ordered[0].get('id')] if d_ordered else [],
                'target': {'x': target_x, 'y': target_y},
                'started_at': int(time.time()),
            }

            # Add branching options if T-shape detected (defender can pick 2 of 3+ hidden ships)
            if defender_hidden_ids:
                # The branching_options lists the hidden ships the defender can choose from
                battle_data['pending_combat']['branching_options'] = defender_hidden_ids
                # Mark which ones are already selected (initially none)
                battle_data['pending_combat']['branching_selected_ids'] = []
                logger.info(f"Branching options added for defender: {defender_hidden_ids}")
            
            # Add branching options for attacker if detected
            if attacker_hidden_ids:
                battle_data['pending_combat']['attacker_branching_options'] = attacker_hidden_ids
                battle_data['pending_combat']['attacker_branching_selected_ids'] = []
                logger.info(f"Branching options added for attacker: {attacker_hidden_ids}")

            # Логируем для отладки
            logger.info(f"Battle started: {len(a_ordered)} attackers vs {len(d_ordered)} defenders")
            logger.info(f"Attacker IDs: {battle_data['pending_combat']['attacker_ship_ids']}")
            logger.info(f"Defender IDs: {battle_data['pending_combat']['defender_ship_ids']}")
            logger.info(f"Attacker ship ID: {attacker.get('id')}, Target ship ID: {target_ship_id}")
            logger.info(f"My ships count: {len(my_ships)}, Opponent ships count: {len(opponent_ships)}")
            logger.info(f"My ships IDs: {[s.get('id') for s in my_ships]}")
            logger.info(f"Opponent ships IDs: {[s.get('id') for s in opponent_ships]}")

            # Пометим ЦЕЛЕВУЮ фишку (для UI) — это корабль, на который атакуют
            if target_ship_id:
                battle_data['pending_combat']['selected_ship_id'] = target_ship_id
            
            # Пометим также атакующего для UI
            if attacker.get('id'):
                battle_data['pending_combat']['attacker_ship_id'] = attacker.get('id')

            # Раскрываем первого атакующего (a_ordered[0]) и целевого защитника (d_ordered[0])
            # из positions
            if a_ordered:
                attacker_first_id = a_ordered[0].get('id')
                attacker_first = next((s for s in my_ships if s.get('id') == attacker_first_id), None)
                if attacker_first:
                    attacker_first['revealed'] = True
                    logger.info(f"Revealed first attacker: {attacker_first_id}")
                else:
                    logger.warning(f"Attacker first ship not found in my_ships: {attacker_first_id}")
            
            if d_ordered:
                defender_first_id = d_ordered[0].get('id')
                defender_first = next((s for s in opponent_ships if s.get('id') == defender_first_id), None)
                if defender_first:
                    defender_first['revealed'] = True
                    logger.info(f"Revealed first defender (target): {defender_first_id}")
                else:
                    logger.warning(f"Defender first ship not found in opponent_ships: {defender_first_id}")

            # Определяем кто слабее по РАСКРЫТЫМ фишкам - тот и показывает следующую фишку
            a_ships_for_strength = battle_data.get('positions', {}).get(str(user_id), []) or []
            d_ships_for_strength = battle_data.get('positions', {}).get(str(opponent_id), []) or []
            a_by_id_for_strength = {s.get('id'): s for s in a_ships_for_strength}
            d_by_id_for_strength = {s.get('id'): s for s in d_ships_for_strength}
            a_ordered_for_str = [a_by_id_for_strength.get(i) for i in [s.get('id') for s in a_ordered] if i in a_by_id_for_strength]
            d_ordered_for_str = [d_by_id_for_strength.get(i) for i in [s.get('id') for s in d_ordered] if i in d_by_id_for_strength]
            a_ordered_for_str = [s for s in a_ordered_for_str if s]
            d_ordered_for_str = [s for s in d_ordered_for_str if s]

            # Считаем силу по РАСКРЫТЫМ фишкам (после раскрытия первой фишки каждой стороны)
            a_strength_revealed = _poker_strength(a_ordered_for_str, 1)
            d_strength_revealed = _poker_strength(d_ordered_for_str, 1)

            # Тот, кто слабее по раскрытым фишкам — показывает следующую.
            # При равенстве сил первым ходит атакующий.
            if a_strength_revealed <= d_strength_revealed:
                next_actor = 'attacker'
                next_actor_id = user_id
                logger.info(f"Attacker shows next (a={a_strength_revealed} <= d={d_strength_revealed})")
            else:
                next_actor = 'defender'
                next_actor_id = opponent_id
                logger.info(f"Defender shows next (d={d_strength_revealed} < a={a_strength_revealed})")

            # Обновляем next_actor в pending_combat
            battle_data['pending_combat']['next_actor'] = next_actor

            # Передаём текущий ход в битве тому, кто слабее
            battle.current_turn_player_id = next_actor_id
            battle.status = 'TURN_P2' if next_actor_id == game.player2_id else 'TURN_P1'
            battle_data['current_turn'] = next_actor_id
            battle_data['status'] = battle.status

            # Сбрасываем таймер хода при начале группового боя
            battle_data['move_timer'] = 30
            battle.move_start_time = int(time.time())

            battle.positions = json.dumps(battle_data)
            battle.save()
            return jsonify({'ok': True, 'battle': battle_data, 'pending_combat': battle_data.get('pending_combat')})

        winner_id = check_victory(battle_data, game)
        if winner_id is not None:
            battle.status = 'finished'
            game.status = 'finished'
            game.save()
            battle_data['status'] = 'finished'
            battle_data['winner_id'] = winner_id
            battle.positions = json.dumps(battle_data)
            battle.save()
            return jsonify({'ok': True, 'victory': winner_id != -1, 'draw': winner_id == -1, 'winner_id': winner_id, 'battle': battle_data})

        if not battle_result.get('defender_loses_turn', False):
            battle.current_turn_player_id = opponent_id
        battle.move_start_time = int(time.time())
        battle.status = 'TURN_P2' if battle.current_turn_player_id == game.player2_id else 'TURN_P1'
        battle_data['move_timer'] = 30  # Сбрасываем таймер хода
        battle.positions = json.dumps(battle_data)
        battle.save()

        timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
        if timer:
            timer.current_turn_player_id = battle.current_turn_player_id
            timer.current_turn_start_time = battle.move_start_time
            timer.save()

        return jsonify({'ok': True, 'battle': battle_data})

    return jsonify({'ok': False, 'error': 'Неверный запрос'})


@app.route('/test/generate_ships/<zone>')
def test_generate_ships(zone: str) -> Any:
    if zone not in ['top', 'bottom']:
        return jsonify({'error': 'Неверная зона. Используйте "top" или "bottom"'}), 400
    try:
        ships = generate_battleship_field(zone)
        return jsonify(ships)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _require_autotest_token() -> Optional[Any]:
    token = os.environ.get('AUTOTEST_TOKEN')
    if not token:
        return jsonify({'ok': False, 'error': 'AUTOTEST_TOKEN не задан на сервере'}), 403

    provided = request.headers.get('X-Autotest-Token')
    if not provided or provided != token:
        return jsonify({'ok': False, 'error': 'Недостаточно прав (autotest token)'}), 403
    return None


@app.route('/test/autotest/set_battle_state/<int:game_id>', methods=['POST'])
def autotest_set_battle_state(game_id: int) -> Any:
    deny = _require_autotest_token()
    if deny is not None:
        return deny

    game = Game.get_or_none(Game.id == game_id)
    if not game or not game.player1_id or not game.player2_id:
        return jsonify({'ok': False, 'error': 'Игра не найдена или нет двух игроков'})

    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        init_battle_state(game_id, game.player1_id, game.player2_id)
        battle = BattleState.get_or_none(BattleState.game_id == game_id)
        if not battle:
            return jsonify({'ok': False, 'error': 'Не удалось инициализировать бой'})

    data = request.get_json() or {}
    p1_ships = data.get('p1_ships')
    p2_ships = data.get('p2_ships')
    current_turn = data.get('current_turn')

    if not isinstance(p1_ships, list) or not isinstance(p2_ships, list):
        return jsonify({'ok': False, 'error': 'Нужны p1_ships и p2_ships (списки кораблей)'}), 400

    try:
        battle_data = json.loads(battle.positions)
    except Exception:
        battle_data = {}

    now = int(time.time())
    battle_data['positions'] = {
        str(game.player1_id): p1_ships,
        str(game.player2_id): p2_ships,
    }
    battle_data['pending_combat'] = None
    battle_data.pop('pending_combat', None)

    # минимальные поля для корректной работы фронта/таймеров
    battle_data['current_turn'] = int(current_turn) if current_turn else (battle.current_turn_player_id or game.player1_id)
    battle_data['status'] = 'TURN_P1' if battle_data['current_turn'] == game.player1_id else 'TURN_P2'
    battle_data['move_start_time'] = now
    battle_data.setdefault('pauses_p1', {'long': 1, 'short': 1})
    battle_data.setdefault('pauses_p2', {'long': 1, 'short': 1})
    battle_data.setdefault('killed_ships_p1', {})
    battle_data.setdefault('killed_ships_p2', {})
    battle_data.setdefault('groups', {})

    battle.current_turn_player_id = battle_data['current_turn']
    battle.status = battle_data['status']
    battle.move_start_time = now
    battle.positions = json.dumps(battle_data)
    battle.save()

    timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
    if timer:
        timer.game_phase = 'battle'
        timer.current_turn_player_id = battle.current_turn_player_id
        timer.current_turn_start_time = now
        timer.save()

    return jsonify({'ok': True, 'battle': battle_data})


@app.route('/test/autotest/force_turn/<int:game_id>', methods=['POST'])
def autotest_force_turn(game_id: int) -> Any:
    deny = _require_autotest_token()
    if deny is not None:
        return deny

    game = Game.get_or_none(Game.id == game_id)
    if not game:
        return jsonify({'ok': False, 'error': 'Игра не найдена'})
    battle = BattleState.get_or_none(BattleState.game_id == game_id)
    if not battle:
        return jsonify({'ok': False, 'error': 'Бой не найден'})

    data = request.get_json() or {}
    player_id = data.get('player_id')
    if not player_id:
        return jsonify({'ok': False, 'error': 'Нужен player_id'})
    try:
        player_id = int(player_id)
    except Exception:
        return jsonify({'ok': False, 'error': 'Некорректный player_id'})

    if player_id not in (game.player1_id, game.player2_id):
        return jsonify({'ok': False, 'error': 'player_id не участник игры'})

    now = int(time.time())
    try:
        battle_data = json.loads(battle.positions)
    except Exception:
        battle_data = {}

    battle.current_turn_player_id = player_id
    battle.move_start_time = now
    battle.status = 'TURN_P1' if player_id == game.player1_id else 'TURN_P2'
    battle.save()

    battle_data['current_turn'] = player_id
    battle_data['status'] = battle.status
    battle_data['move_start_time'] = now
    battle.positions = json.dumps(battle_data)
    battle.save()

    timer = GameTimer.get_or_none(GameTimer.game_id == game_id)
    if timer:
        timer.game_phase = 'battle'
        timer.current_turn_player_id = player_id
        timer.current_turn_start_time = now
        timer.save()

    return jsonify({'ok': True, 'battle': battle_data})


# =============================================================================
# СТАТИЧЕСКИЕ ФАЙЛЫ (продакшн)
# =============================================================================

FRONTEND_DIST = os.path.join(os.path.dirname(__file__), 'frontend', 'dist')

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_frontend(path):
    if path and os.path.exists(os.path.join(FRONTEND_DIST, path)):
        return send_from_directory(FRONTEND_DIST, path)
    return send_from_directory(FRONTEND_DIST, 'index.html')


# =============================================================================
# ЗАПУСК ПРИЛОЖЕНИЯ
# =============================================================================

socketio = SocketIO(app, cors_allowed_origins='*')


@socketio.on('connect')
def handle_connect():
    user_id = session.get('user_id')
    if user_id:
        join_room(f'user_{user_id}')
        logger.info(f'WebSocket connected: user {user_id}')


@socketio.on('join_game')
def handle_join_game(data):
    game_id = data.get('game_id')
    if game_id:
        room = f'game_{game_id}'
        join_room(room)
        logger.info(f'User joined game room: {room}')


@socketio.on('leave_game')
def handle_leave_game(data):
    game_id = data.get('game_id')
    if game_id:
        leave_room(f'game_{game_id}')


def emit_game_state(game_id: int, battle_data: dict, user_id: Optional[int] = None) -> None:
    """Вещает состояние битвы всем игрокам в комнате игры."""
    try:
        now = int(time.time())
        # АКТУАЛЬНЫЕ ТАЙМЕРЫ, вычисленные на сервере (source of truth).
        # Клиент использует их как таргет-таймстампы и сам пересчитывает
        # отображение через визуальный тикер (target - Date.now()).
        payload = dict(battle_data)
        payload['match_remaining'] = _compute_match_remaining(battle_data, now)
        move_start = int(battle_data.get('move_start_time') or now)
        payload['move_time_left'] = max(0, int(battle_data.get('move_timer') or 30) - (now - move_start))
        payload['server_time'] = now
        payload['match_started_at'] = int(battle_data.get('match_started_at') or now)
        payload['accumulated_pause_time'] = int(battle_data.get('accumulated_pause_time') or 0)
        if user_id is not None:
            payload['for_user'] = user_id

        socketio.emit('game_update', {
            'game_id': game_id,
            'battle': payload,
            'timestamp': now
        }, room=f'game_{game_id}')
    except Exception as e:
        logger.warning(f'Failed to emit game state: {e}')


if __name__ == '__main__':
    init_db()
    app.run(debug=False, host='127.0.0.1', port=8000)
