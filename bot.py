import telebot
from telebot import types
import json, datetime, re, os, io, threading
import matplotlib
matplotlib.use('Agg') # headless, иначе на серваке упадет
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import data_parser
from skyfield.api import load, wgs84, EarthSatellite

# Настройки сети определяются окружением пользователя.
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("Не задан TELEGRAM_BOT_TOKEN. См. README.md")
bot = telebot.TeleBot(TOKEN)

# храним стейты юзеров, чтобы не терять на каком они шаге
user_states = {}
graph_lock = threading.Lock()

MONTHS_RU = ["января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря"]

def fmt_date(date_str, time_str=None):
    d = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    res = f"{d.day} {MONTHS_RU[d.month - 1]} {d.year}"
    return f"{res}, {time_str} UTC" if time_str else f"{res} UTC"

MENU_TEXT = "📋 **Главное меню**\n\nВыберите необходимое действие:"

def ack_callback(call, text=""):
    try: bot.answer_callback_query(call.id, text)
    except: pass

def update_nav(call, text, markup=None):
    # пытаемся отредактировать навигационное сообщение, чтобы не спамить в чат
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              parse_mode="Markdown", reply_markup=markup)
    except Exception as e:
        print("edit_nav err:", e)
    user_states.setdefault(call.message.chat.id, {})['nav_id'] = call.message.message_id

def load_ephem():
    try: return load('de421.bsp')
    except Exception as e:
        print(f"ephem broken ({e}), redownloading...")
        if os.path.exists('de421.bsp'): os.remove('de421.bsp')
        return load('de421.bsp')

planets = load_ephem()
earth = planets['earth']
sun = planets['sun']

def get_main_kb():
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.add(
        types.InlineKeyboardButton("📊 Анализ окна", callback_data="analyze"),
        types.InlineKeyboardButton("⚖️ Сравнение", callback_data="compare")
    )
    mk.add(
        types.InlineKeyboardButton("🕰 Исторический режим", callback_data="replay"),
        types.InlineKeyboardButton("📡 Статус источников", callback_data="status")
    )
    mk.add(types.InlineKeyboardButton("🏆 Лучшее окно (/best)", callback_data="best_btn"))
    mk.add(types.InlineKeyboardButton("❓ Помощь", callback_data="help"))
    return mk

def get_back_kb():
    mk = types.InlineKeyboardMarkup()
    mk.add(types.InlineKeyboardButton("🔙 Назад", callback_data="main_menu"))
    return mk

def get_refresh_kb():
    mk = types.InlineKeyboardMarkup()
    mk.add(
        types.InlineKeyboardButton("🔄 Обновить данные", callback_data="refresh"),
        types.InlineKeyboardButton("🔙 Назад", callback_data="main_menu")
    )
    return mk

def calc_orbit_flags(line1, line2, start_dt, hours):
    # считаем тень и SAA. шаг 10 минут, как в доках рекомендуют
    try:
        ts = load.timescale()
        sat = EarthSatellite(line1, line2, "ISS")
        shadow_mins = 0
        saa_hits = 0
        step = 10
        steps_total = int((hours * 60) / step)
        
        for i in range(steps_total + 1):
            curr_t = start_dt + datetime.timedelta(minutes=i * step)
            t = ts.utc(curr_t.year, curr_t.month, curr_t.day, curr_t.hour, curr_t.minute, curr_t.second)
            
            # тень
            sun_obs = earth.at(t).observe(sun)
            alt, _, _ = sun_obs.apparent().altaz()
            if alt.degrees < 0:
                shadow_mins += step
                
            # SAA (Южно-Атлантическая аномалия)
            subpt = wgs84.subpoint(sat.at(t))
            lat, lon = subpt.latitude.degrees, subpt.longitude.degrees
            if -50 <= lat <= 0 and -90 <= lon <= -30:
                saa_hits += 1
                
        return shadow_mins, saa_hits
    except Exception as e:
        print("orbit calc failed:", e)
        return 0, 0

def build_risk_text(max_kp, overlap, shadow_mins, saa_hits, duration, curr_kp):
    shadow_pct = round((shadow_mins / (duration * 60)) * 100, 1) if duration else 0
    
    if max_kp >= 7:
        lvl = "🔴 ПОВЫШЕННЫЙ РИСК"
        reason = (f"прогнозируется геомагнитная буря (макс. Kp={max_kp:.0f}), "
                  f"пересечение с окном ВКД составляет {overlap:.1f} ч. "
                  f"Высокая геомагнитная активность является индикатором возмущенной космической среды")
    elif max_kp >= 5:
        lvl = "🟡 ТРЕБУЕТ ВНИМАНИЯ"
        reason = (f"прогнозируется рост геомагнитной активности (макс. Kp={max_kp:.0f}), "
                  f"пересечение с окном ВКД составляет {overlap:.1f} ч. "
                  f"Kp ≥ 5 является прокси-показателем возмущения, что может косвенно влиять на условия работ")
    else:
        lvl = "🟢 НИЗКИЙ"
        reason = (f"максимальный прогнозируемый Kp ({max_kp:.0f}) не превышает порог внимания (5.0), "
                  f"текущий Kp={curr_kp}. Серьезных геомагнитных ограничений не выявлено")
                  
    orb_notes = []
    if shadow_pct >= 50:
        orb_notes.append(f"⚠️ {shadow_mins} мин. ({shadow_pct}% окна) приходится на тень Земли — возможны ограничения по освещенности и терморегуляции")
    elif shadow_mins > 0:
        orb_notes.append(f"ℹ️ {shadow_mins} мин. в тени Земли ({shadow_pct}% окна) — штатный режим, учтено при планировании")
        
    if saa_hits >= 3:
        orb_notes.append(f"⚠️ {saa_hits} прохода через Южно-Атлантическую аномалию — зона повышенной радиации, рекомендуется учитывать при планировании")
    elif saa_hits > 0:
        orb_notes.append(f"ℹ️ {saa_hits} прохода через Южно-Атлантическую аномалию — в пределах штатных значений для низкой орбиты МКС")
        
    out = f"**Обоснование:** Оценка «{lvl}» выставлена, так как {reason}."
    if orb_notes:
        out += "\n\n**Орбитальные факторы:**\n" + "\n".join(orb_notes)
        
    if max_kp >= 7:
        out += "\n\n**Рекомендация:** Рассмотрите перенос начала ВКД или сокращение длительности работ."
    elif max_kp >= 5:
        out += "\n\n**Рекомендация:** Возможен мониторинг ситуации. При стабильности прогноза работы допустимы с повышенной осторожностью."
    else:
        out += "\n\n**Рекомендация:** Условия благоприятны для проведения ВКД в указанном окне."
        
    return lvl, out

def draw_kp_graph(date_str, time_str, dur, forecasts, title="Прогноз Kp"):
    with graph_lock:
        try:
            start_dt = datetime.datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
            end_dt = start_dt + datetime.timedelta(hours=dur)
            
            times, kps = [], []
            for p in forecasts[:12]:
                try:
                    times.append(datetime.datetime.strptime(p['time_utc'], "%Y-%m-%d %H:%M UTC"))
                    kps.append(p['kp_numeric'])
                except: continue
                
            if not times: return None
            
            fig, ax = plt.subplots(figsize=(10, 5))
            ax.plot(times, kps, 'b-o', linewidth=2, markersize=5, label='Kp индекс')
            ax.axhline(y=5, color='orange', linestyle='--', linewidth=1, alpha=0.7, label='Порог внимания (Kp=5)')
            ax.axhline(y=7, color='red', linestyle='--', linewidth=1, alpha=0.7, label='Порог риска (Kp=7)')
            ax.axvspan(start_dt, end_dt, color='green', alpha=0.2, label=f'Окно ВКД ({dur} ч.)')
            
            ax.set_xlabel('Время (UTC)', fontsize=12)
            ax.set_ylabel('Kp индекс', fontsize=12)
            ax.set_title(title, fontsize=14, fontweight='bold')
            ax.legend(loc='upper left', fontsize=10)
            ax.grid(True, alpha=0.3)
            ax.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M'))
            plt.setp(ax.get_xticklabels(), rotation=45, ha='right')
            
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=100, bbox_inches='tight')
            plt.close(fig)
            buf.seek(0)
            # если файл слишком маленький, значит matplotlib что-то сломал
            if buf.getbuffer().nbytes < 8000: return None
            return buf
        except Exception as e:
            print("graph err:", e)
            return None

def draw_compare_graph(d1, t1, dur1, d2, t2, dur2, forecasts):
    with graph_lock:
        try:
            s1 = datetime.datetime.strptime(f"{d1} {t1}", "%Y-%m-%d %H:%M")
            e1 = s1 + datetime.timedelta(hours=dur1)
            s2 = datetime.datetime.strptime(f"{d2} {t2}", "%Y-%m-%d %H:%M")
            e2 = s2 + datetime.timedelta(hours=dur2)
            
            times, kps = [], []
            for p in forecasts[:12]:
                try:
                    times.append(datetime.datetime.strptime(p['time_utc'], "%Y-%m-%d %H:%M UTC"))
                    kps.append(p['kp_numeric'])
                except: continue
            if not times: return None
            
            fig, ax = plt.subplots(figsize=(10, 5))
            ax.plot(times, kps, 'b-o', linewidth=2, markersize=5, label='Kp индекс')
            ax.axhline(y=5, color='orange', linestyle='--', linewidth=1, alpha=0.7, label='Порог внимания (Kp=5)')
            ax.axhline(y=7, color='red', linestyle='--', linewidth=1, alpha=0.7, label='Порог риска (Kp=7)')
            
            ax.axvspan(s1, e1, color='green', alpha=0.25, label=f'Окно А: {d1} {t1}')
            ax.axvline(x=s1, color='green', linestyle='-', linewidth=2)
            ax.axvline(x=e1, color='green', linestyle='-', linewidth=2)
            
            ax.axvspan(s2, e2, color='purple', alpha=0.25, label=f'Окно Б: {d2} {t2}')
            ax.axvline(x=s2, color='purple', linestyle='-', linewidth=2)
            ax.axvline(x=e2, color='purple', linestyle='-', linewidth=2)
            
            ax.set_xlabel('Время (UTC)', fontsize=12)
            ax.set_ylabel('Kp индекс', fontsize=12)
            ax.set_title('Сравнение окон ВКД: А vs Б', fontsize=14, fontweight='bold')
            ax.legend(loc='upper left', fontsize=9)
            ax.grid(True, alpha=0.3)
            ax.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M'))
            plt.setp(ax.get_xticklabels(), rotation=45, ha='right')
            
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=100, bbox_inches='tight')
            plt.close(fig)
            buf.seek(0)
            if buf.getbuffer().nbytes < 8000: return None
            return buf
        except Exception as e:
            print("cmp graph err:", e)
            return None

def get_data():
    try:
        with open('space_data.json', 'r', encoding='utf-8') as f:
            return json.load(f)
    except: return None

def get_history(date_str):
    try:
        with open('history_data.json', 'r', encoding='utf-8') as f:
            data = json.load(f)
        for k in data:
            if date_str in k: return data[k]
        return None
    except: return None

# ================= ХЕНДЛЕРЫ =================

@bot.message_handler(commands=['start'])
def cmd_start(msg):
    txt = (
        "👋 **Добро пожаловать в EVA Guardian!**\n\n"
        "Сервис для оценки условий проведения внекорабельной деятельности (ВКД) на МКС.\n\n"
        "⚠️ **Важно:** Это исследовательский прототип. Окончательное решение о допуске к ВКД принимают уполномоченные специалисты.\n\n"
        + MENU_TEXT
    )
    m = bot.send_message(msg.chat.id, txt, parse_mode="Markdown", reply_markup=get_main_kb())
    user_states.setdefault(msg.chat.id, {})['nav_id'] = m.message_id

@bot.callback_query_handler(func=lambda c: c.data == "main_menu")
def cb_main(c):
    cid = c.message.chat.id
    nav_id = user_states.get(cid, {}).get('nav_id', c.message.message_id)
    try:
        bot.edit_message_text(MENU_TEXT, cid, nav_id, parse_mode="Markdown", reply_markup=get_main_kb())
    except:
        m = bot.send_message(cid, MENU_TEXT, parse_mode="Markdown", reply_markup=get_main_kb())
        nav_id = m.message_id
    user_states.setdefault(cid, {})['nav_id'] = nav_id

@bot.callback_query_handler(func=lambda c: c.data == "analyze")
def cb_analyze(c):
    user_states.setdefault(c.message.chat.id, {})['step'] = 'analyze_input'
    update_nav(c, (
        "📊 **Анализ окна ВКД**\n\n"
        "Введите параметры в формате:\n"
        "`ГГГГ-ММ-ДД ЧЧ:ММ длительность`\n\n"
        "📌 **Правила:**\n"
        "• Время строго в UTC\n"
        "• Длительность: от 1 до 8 часов\n"
        "• Пример: `2026-09-20 14:00 4`\n\n"
        "Это означает: начало 20 сентября 2026, 14:00 UTC, длительность 4 часа"
    ), get_back_kb())

@bot.callback_query_handler(func=lambda c: c.data == "compare")
def cb_compare(c):
    user_states.setdefault(c.message.chat.id, {})['step'] = 'compare_input'
    update_nav(c, (
        "⚖️ **Сравнение двух окон ВКД**\n\n"
        "Введите параметры в формате:\n"
        "`дата1 время1 длительность дата2 время2 длительность`\n\n"
        "📌 **Правила:**\n"
        "• Длительность должна быть одинаковой!\n"
        "• Пример: `2026-09-20 14:00 4 2026-09-20 20:00 4`\n\n"
        "Это сравнит окна:\n"
        "1️⃣ 20 сентября 2026, 14:00–18:00 UTC\n"
        "2️⃣ 20 сентября 2026, 20:00–00:00 UTC"
    ), get_back_kb())

@bot.callback_query_handler(func=lambda c: c.data == "replay")
def cb_replay(c):
    user_states.setdefault(c.message.chat.id, {})['step'] = 'replay_input'
    update_nav(c, (
        "🕰 **Исторический режим (Replay)**\n\n"
        "Введите дату, время и длительность:\n"
        "`ГГГГ-ММ-ДД ЧЧ:ММ длительность`\n\n"
        "📌 **Доступный период:** с 1 мая по 30 июня 2024 года\n"
        "• Пример: `2024-05-10 12:00 3`\n\n"
        "💡 **Совет:** 10 мая 2024 была мощная геомагнитная буря G5!"
    ), get_back_kb())

@bot.callback_query_handler(func=lambda c: c.data == "status")
def cb_status(c):
    d = get_data()
    if not d:
        update_nav(c, "❌ Данные недоступны.", get_refresh_kb())
        return
    tle = d.get('iss_orbit', {})
    w = d.get('space_weather', {})
    tle_st = "🟢 OK" if tle.get('status') == 'success' else "🔴 Ошибка"
    w_st = "🟢 OK" if w.get('status') == 'success' else "🔴 Ошибка"
    
    txt = (
        f"🟢 **Статус источников данных**\n\n"
        f"**CelesTrak GP (орбита МКС):** {tle_st}\n"
        f"🔗 [Открыть источник]({tle.get('source_url', '#')})\n"
        f"• Эпоха TLE: {tle.get('data', {}).get('epoch_utc', 'N/A')} (давность {tle.get('data', {}).get('age_hours', 'N/A')} ч.)\n\n"
        f"**NOAA SWPC (космическая погода):** {w_st}\n"
        f"🔗 [Открыть источник]({w.get('source_url', '#')})\n"
        f"• Текущий Kp: {w.get('data', {}).get('current_kp', 'N/A')}\n"
        f"• Прогноз опубликован: {w.get('data', {}).get('forecast_issued', 'N/A')}\n\n"
        f"📅 Данные загружены: {d.get('generated_at_utc', 'N/A')}"
    )
    update_nav(c, txt, get_refresh_kb())

@bot.callback_query_handler(func=lambda c: c.data == "refresh")
def cb_refresh(c):
    update_nav(c, "🔄 Обновление данных...", get_back_kb())
    data_parser.main()
    update_nav(c, "✅ Данные успешно обновлены!\n\n" + MENU_TEXT, get_main_kb())

@bot.callback_query_handler(func=lambda c: c.data == "help")
def cb_help(c):
    update_nav(c, (
        "📖 **Помощь и инструкции**\n\n"
        "**Команды:**\n"
        "• /start - главное меню\n"
        "• /refresh - обновить данные\n"
        "• /best N - поиск лучшего окна (N = 1-8 ч.)\n"
        "• /mock_fail tle|noaa|off - имитация сбоя источника\n\n"
        "**Формат ввода:** ГГГГ-ММ-ДД ЧЧ:ММ длительность\n"
        "Пример: `2026-09-20 14:00 4`\n\n"
        "⚠️ Все время в UTC; длительность 1-8 ч.; для сравнения длительность одинаковая.\n\n"
        "💡 Результаты расчётов остаются в истории чата; меню и подсказки редактируются в одном сообщении."
    ), get_back_kb())

@bot.callback_query_handler(func=lambda c: c.data == "best_btn")
def cb_best_btn(c):
    update_nav(c, "🏆 Введите команду `/best 4` (цифра — длительность 1-8 ч.)", get_back_kb())

@bot.callback_query_handler(func=lambda c: c.data.startswith("show_graph_"))
def cb_show_graph(c):
    ack_callback(c, "⏳ Строю график...")
    try:
        _, _, ds, ts, dur = c.data.split("_")
        dur = int(dur)
        d = get_data()
        if not d:
            bot.send_message(c.message.chat.id, "❌ Нет данных для графика. Нажмите /refresh")
            return
        fcs = d.get('space_weather', {}).get('data', {}).get('forecast_points', [])
        buf = draw_kp_graph(ds, ts, dur, fcs, f"Прогноз Kp: {fmt_date(ds, ts)}")
        if buf:
            bot.send_photo(c.message.chat.id, buf, caption="📈 Визуализация прогноза Kp индекса")
        else:
            bot.send_message(c.message.chat.id, "⚠️ Не удалось построить график: недостаточно точек прогноза.")
    except Exception as e:
        print("show_graph err:", e)
        bot.send_message(c.message.chat.id, f"⚠️ Ошибка графика: {e}")

@bot.callback_query_handler(func=lambda c: c.data.startswith("cmp_"))
def cb_cmp_graph(c):
    ack_callback(c, "⏳ Строю график сравнения...")
    try:
        _, d1, t1, dur1, d2, t2, dur2 = c.data.split("_")
        dur1, dur2 = int(dur1), int(dur2)
        d = get_data()
        if not d:
            bot.send_message(c.message.chat.id, "❌ Нет данных для графика. Нажмите /refresh")
            return
        fcs = d.get('space_weather', {}).get('data', {}).get('forecast_points', [])
        buf = draw_compare_graph(d1, t1, dur1, d2, t2, dur2, fcs)
        if buf:
            bot.send_photo(c.message.chat.id, buf, caption="📈 Сравнение окон ВКД: зелёное — Вариант А, фиолетовое — Вариант Б")
        else:
            bot.send_message(c.message.chat.id, "⚠️ Не удалось построить график сравнения: недостаточно точек прогноза.")
    except Exception as e:
        print("cmp_graph err:", e)
        bot.send_message(c.message.chat.id, f"⚠️ Ошибка графика: {e}")

@bot.callback_query_handler(func=lambda c: c.data.startswith("save_"))
def cb_save(c):
    ack_callback(c, "⏳ Формирую отчет...")
    cid = c.message.chat.id
    if 'last_report' not in user_states.get(cid, {}):
        bot.send_message(cid, "❌ Нет данных для сохранения. Сначала выполните анализ.")
        return
    txt = user_states[cid]['last_report']
    buf = io.BytesIO(txt.encode('utf-8'))
    buf.name = f"EVA_Report_{datetime.datetime.now().strftime('%Y%m%d_%H%M')}.txt"
    bot.send_document(cid, buf, caption="📄 Ваш отчет готов к скачиванию!")

@bot.callback_query_handler(func=lambda c: c.data.startswith("plan_"))
def cb_plan(c):
    parts = c.data.split("_")
    if len(parts) < 5: return
    ack_callback(c, "⏳ Пересчитываю план...")
    
    op, ds, ts = parts[1], parts[2], parts[3]
    dur = int(parts[4])
    start_dt = datetime.datetime.strptime(f"{ds} {ts}", "%Y-%m-%d %H:%M")
    
    note = ""
    if op == 'p1h': start_dt += datetime.timedelta(hours=1)
    elif op == 'm1h': start_dt -= datetime.timedelta(hours=1)
    elif op == 'pdur':
        dur += 1
        note = "⚠️ *Изменение длительности обработано как ИЗМЕНЕНИЕ ПЛАНА, а не как улучшение при прежних условиях.*\n\n"
    elif op == 'mdur':
        dur -= 1
        note = "⚠️ *Сокращение ВКД обработано как ИЗМЕНЕНИЕ ПЛАНА, а не как улучшение при прежних условиях.*\n\n"
        
    if dur < 1 or dur > 8:
        bot.send_message(c.message.chat.id, "❌ Длительность вне диапазона 1-8 часов. План не изменен.")
        return
        
    edit_id = user_states.get(c.message.chat.id, {}).get('result_id')
    run_analysis(c.message.chat.id, start_dt.strftime("%Y-%m-%d"), start_dt.strftime("%H:%M"), dur, note=note, edit_id=edit_id)

@bot.callback_query_handler(func=lambda c: c.data.startswith("bestsel_"))
def cb_bestsel(c):
    ack_callback(c, "⏳ Строю полный анализ окна...")
    try:
        _, ds, ts, dur = c.data.split("_")
        run_analysis(c.message.chat.id, ds, ts, int(dur))
    except Exception as e:
        print("bestsel err:", e)
        bot.send_message(c.message.chat.id, f"⚠️ Не удалось построить анализ: {e}")

def make_report_txt(ds, ts, dur, max_kp, overlap, sh, saa, tle_d, w_d):
    lvl = "НИЗКИЙ"
    if max_kp >= 7: lvl = "ПОВЫШЕННЫЙ"
    elif max_kp >= 5: lvl = "ТРЕБУЕТ ВНИМАНИЯ"
    
    return (
        "=== ОТЧЕТ EVA GUARDIAN ===\n"
        f"Дата формирования: {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M UTC')}\n\n"
        f"ПАРАМЕТРЫ ВКД:\n"
        f"Начало: {fmt_date(ds, ts)}\n"
        f"Длительность: {dur} ч.\n"
        f"Итоговый уровень риска: {lvl}\n\n"
        f"1. ОРБИТАЛЬНЫЕ УСЛОВИЯ (МКС)\n"
        f"Источник: {tle_d.get('source', 'N/A')}\n"
        f"Ссылка: {tle_d.get('source_url', 'N/A')}\n"
        f"Эпоха TLE: {tle_d['data'].get('epoch_utc', 'N/A')}\n"
        f"Расчетные условия: {sh} мин. в тени Земли, {saa} проходов через SAA.\n\n"
        f"2. КОСМИЧЕСКАЯ ПОГОДА\n"
        f"Источник: {w_d.get('source', 'N/A')}\n"
        f"Ссылка: {w_d.get('source_url', 'N/A')}\n"
        f"Текущий Kp: {w_d['data'].get('current_kp', 'N/A')}\n"
        f"Прогноз макс. Kp в окне: {max_kp:.0f} (пересечение {overlap:.1f} ч.)\n\n"
        f"ДИСКЛЕЙМЕР:\nСервис является исследовательским прототипом. Решение о допуске к ВКД принимают уполномоченные специалисты."
    )

def run_analysis(cid, ds, ts, dur, note="", edit_id=None):
    d = get_data()
    if not d:
        bot.send_message(cid, "❌ Данные недоступны. Нажмите /refresh", reply_markup=get_refresh_kb())
        return
        
    tle = d.get('iss_orbit', {})
    w = d.get('space_weather', {})
    if tle.get('status') != 'success' or w.get('status') != 'success':
        bot.send_message(cid, "⚠️ **Источник данных недоступен.**\n\nОценка невозможна. Обновите данные.", parse_mode="Markdown", reply_markup=get_refresh_kb())
        return
        
    start_dt = datetime.datetime.strptime(f"{ds} {ts}", "%Y-%m-%d %H:%M")
    end_dt = start_dt + datetime.timedelta(hours=dur)
    
    if 'line1' not in tle.get('data', {}) or 'line2' not in tle.get('data', {}):
        sh, saa = 0, 0
    else:
        sh, saa = calc_orbit_flags(tle['data']['line1'], tle['data']['line2'], start_dt, dur)
        
    max_kp, overlap = 0, 0
    for p in w['data']['forecast_points']:
        try:
            pdt = datetime.datetime.strptime(p['time_utc'], "%Y-%m-%d %H:%M UTC")
            if start_dt <= pdt <= end_dt:
                if p['kp_numeric'] > max_kp: max_kp = p['kp_numeric']
                overlap += 3 # шаг прогноза 3 часа
        except: continue
        
    lvl, just = build_risk_text(max_kp, overlap, sh, saa, dur, w['data']['current_kp'])
    
    txt = (
        f"🛰 **Анализ окна ВКД**\n\n"
        f"📅 **Период:**\n"
        f"Начало: {fmt_date(ds, ts)}\n"
        f"Окончание: {fmt_date(end_dt.strftime('%Y-%m-%d'), end_dt.strftime('%H:%M'))}\n"
        f"Длительность: {dur} ч.\n\n"
        f"**1️⃣ Орбитальные условия (МКС)**\n"
        f"🔗 [Источник данных]({tle.get('source_url', '#')})\n"
        f"• [ВНЕШНИЕ ДАННЫЕ] Эпоха TLE: {tle['data']['epoch_utc']} (давность {tle['data']['age_hours']} ч.)\n"
        f"• [НАШ РАСЧЁТ] Тень Земли: {sh} мин. в окне\n"
        f"• [НАШ РАСЧЁТ] SAA (радиация): {saa} проходов\n\n"
        f"**2️⃣ Космическая погода**\n"
        f"🔗 [Источник данных]({w.get('source_url', '#')})\n"
        f"• [НАБЛЮДЕНИЕ] Текущий Kp: {w['data']['current_kp']}\n"
        f"• [ВНЕШНИЙ ПРОГНОЗ] Макс. Kp в окне: {max_kp:.0f} (выпуск от {w['data']['forecast_issued']})\n"
        f"• [НАШ РАСЧЁТ] Пересечение окна с прогнозом: {overlap:.1f} ч.\n"
        f"• Неопределённость: дискретность прогноза 3 ч; Kp — прокси-показатель\n\n"
        f"**📊 ИТОГОВАЯ ОЦЕНКА:** {lvl}\n\n"
        f"💡 {just}\n\n"
        f"{note}"
        f"_{d.get('disclaimer', '')}_"
    )
    
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.add(
        types.InlineKeyboardButton("📈 График Kp", callback_data=f"show_graph_{ds}_{ts}_{dur}"),
        types.InlineKeyboardButton("💾 Сохранить отчет", callback_data=f"save_{ds}_{ts}_{dur}")
    )
    mk.add(
        types.InlineKeyboardButton("⏪ -1 час", callback_data=f"plan_m1h_{ds}_{ts}_{dur}"),
        types.InlineKeyboardButton("⏩ +1 час", callback_data=f"plan_p1h_{ds}_{ts}_{dur}")
    )
    mk.add(
        types.InlineKeyboardButton("➖ Длит. -1 ч", callback_data=f"plan_mdur_{ds}_{ts}_{dur}"),
        types.InlineKeyboardButton("➕ Длит. +1 ч", callback_data=f"plan_pdur_{ds}_{ts}_{dur}")
    )
    mk.add(types.InlineKeyboardButton("🔙 Вернуться в меню", callback_data="main_menu"))
    
    if edit_id:
        try:
            bot.edit_message_text(txt, cid, edit_id, parse_mode="Markdown", reply_markup=mk)
            res_id = edit_id
        except:
            m = bot.send_message(cid, txt, parse_mode="Markdown", reply_markup=mk)
            res_id = m.message_id
    else:
        m = bot.send_message(cid, txt, parse_mode="Markdown", reply_markup=mk)
        res_id = m.message_id
        
    user_states.setdefault(cid, {})['last_report'] = make_report_txt(ds, ts, dur, max_kp, overlap, sh, saa, tle, w)
    user_states[cid]['result_id'] = res_id
    user_states[cid]['step'] = 'done'

def handle_analyze(msg):
    cid = msg.chat.id
    txt = msg.text.strip()
    m = re.match(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(\d+)', txt)
    if not m:
        bot.send_message(cid, (
            "❌ **Неверный формат ввода**\n\n"
            "Используйте: `ГГГГ-ММ-ДД ЧЧ:ММ длительность`\n"
            "✅ Пример: `2026-09-20 14:00 4` (20 сентября 2026, 14:00 UTC)\n\n"
            "Попробуйте снова или нажмите 'Назад'."
        ), parse_mode="Markdown", reply_markup=get_back_kb())
        return
    ds, ts, dur_s = m.groups()
    dur = int(dur_s)
    if dur < 1 or dur > 8:
        bot.send_message(cid, (
            f"❌ **Недопустимая длительность: {dur} ч.**\n\n"
            "📌 Длительность ВКД: от 1 до 8 часов.\n\n"
            "Попробуйте снова или нажмите 'Назад'."
        ), parse_mode="Markdown", reply_markup=get_back_kb())
        return
    run_analysis(cid, ds, ts, dur)

def handle_compare(msg):
    cid = msg.chat.id
    txt = msg.text.strip()
    m = re.match(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(\d+)', txt)
    if not m:
        bot.send_message(cid, (
            "❌ **Неверный формат**\n\nИспользуйте:\n"
            "`дата1 время1 длительность дата2 время2 длительность`\n\n"
            "✅ Пример: `2026-09-20 14:00 4 2026-09-20 20:00 4`"
        ), parse_mode="Markdown", reply_markup=get_back_kb())
        return
    d1, t1, dur1, d2, t2, dur2 = m.groups()
    dur1, dur2 = int(dur1), int(dur2)
    if dur1 != dur2:
        bot.send_message(cid, f"❌ **Длительность разная!**\n\nОкно 1: {dur1} ч.\nОкно 2: {dur2} ч.\n\nДлительность должна быть одинаковой.", parse_mode="Markdown", reply_markup=get_back_kb())
        return
    if dur1 < 1 or dur1 > 8:
        bot.send_message(cid, "❌ Длительность должна быть 1-8 часов", reply_markup=get_back_kb())
        return
        
    d = get_data()
    if not d:
        bot.send_message(cid, "❌ Данные недоступны", reply_markup=get_refresh_kb())
        return
    w = d.get('space_weather', {})
    if w.get('status') != 'success':
        bot.send_message(cid, "⚠️ Источники недоступны", reply_markup=get_refresh_kb())
        return
        
    def get_metrics(ds, ts, dur):
        s = datetime.datetime.strptime(f"{ds} {ts}", "%Y-%m-%d %H:%M")
        e = s + datetime.timedelta(hours=dur)
        mk, ov = 0, 0
        for p in w['data']['forecast_points']:
            try:
                pdt = datetime.datetime.strptime(p['time_utc'], "%Y-%m-%d %H:%M UTC")
                if s <= pdt <= e:
                    if p['kp_numeric'] > mk: mk = p['kp_numeric']
                    ov += 3
            except: continue
        return s, e, mk, ov
        
    s1, e1, mk1, ov1 = get_metrics(d1, t1, dur1)
    s2, e2, mk2, ov2 = get_metrics(d2, t2, dur2)
    
    if mk1 < mk2:
        win = "✅ Вариант А предпочтительнее"
        rec = f"Меньший пик Kp ({mk1:.0f} против {mk2:.0f}), ниже риски."
    elif mk2 < mk1:
        win = "✅ Вариант Б предпочтительнее"
        rec = f"Меньший пик Kp ({mk2:.0f} против {mk1:.0f}), ниже риски."
    else:
        win = "⚖️ Окна равнозначны"
        rec = "Оба варианта имеют одинаковый уровень риска; оснований предпочесть один недостаточно."
        
    txt = (
        f"⚖️ **Сравнение окон ВКД**\n\n"
        f"**Длительность:** {dur1} ч.\n\n"
        f"**🅰️ Вариант А:**\n"
        f"📅 {fmt_date(d1, t1)} – {e1.strftime('%H:%M')}\n"
        f"🔸 Пик Kp: {mk1:.0f}\n"
        f"🔸 Пересечение с прогнозом: {ov1:.1f} ч.\n\n"
        f"**🅱️ Вариант Б:**\n"
        f"📅 {fmt_date(d2, t2)} – {e2.strftime('%H:%M')}\n"
        f"🔸 Пик Kp: {mk2:.0f}\n"
        f"🔸 Пересечение с прогнозом: {ov2:.1f} ч.\n\n"
        f"**🏆 РЕЗУЛЬТАТ:** {win}\n\n"
        f"💡 *{rec}*"
    )
    mk_kb = types.InlineKeyboardMarkup()
    mk_kb.add(types.InlineKeyboardButton("📈 График сравнения", callback_data=f"cmp_{d1}_{t1}_{dur1}_{d2}_{t2}_{dur2}"))
    mk_kb.add(types.InlineKeyboardButton("🔙 Вернуться в меню", callback_data="main_menu"))
    bot.send_message(cid, txt, parse_mode="Markdown", reply_markup=mk_kb)
    user_states.setdefault(cid, {})['step'] = 'done'

def handle_replay(msg):
    cid = msg.chat.id
    txt = msg.text.strip()
    m = re.match(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(\d+)', txt)
    if not m:
        bot.send_message(cid, "❌ Неверный формат. Используйте: ГГГГ-ММ-ДД ЧЧ:ММ длительность", reply_markup=get_back_kb())
        return
    ds, ts, dur = m.groups()
    dur = int(dur)
    dt_obj = datetime.datetime.strptime(ds, "%Y-%m-%d")
    if dt_obj < datetime.datetime(2024, 5, 1) or dt_obj > datetime.datetime(2024, 6, 30):
        bot.send_message(cid, (
            f"❌ **Дата вне диапазона**\n\nВведена: {fmt_date(ds)}\n"
            f"Доступно: 1 мая – 30 июня 2024\n\n💡 Попробуйте: `2024-05-10 12:00 3`"
        ), parse_mode="Markdown", reply_markup=get_back_kb())
        return
    if dur < 1 or dur > 8:
        bot.send_message(cid, "❌ Длительность: 1-8 часов", reply_markup=get_back_kb())
        return
        
    h = get_history(ds)
    if not h:
        bot.send_message(cid, f"❌ Нет архивных данных за {fmt_date(ds)}\n\n💡 Попробуйте: 2024-05-10 или 2024-05-20", reply_markup=get_back_kb())
        return
        
    mkp = h.get('max_kp', 0)
    desc = h.get('description', 'N/A')
    lvl = "🔴 ВЫСОКИЙ" if mkp >= 7 else "🟡 СРЕДНИЙ" if mkp >= 5 else "🟢 НИЗКИЙ"
    
    txt = (
        f"🕰 **Ретроспективный анализ**\n\n"
        f"📅 {fmt_date(ds, ts)}\n"
        f"⏳ Длительность: {dur} ч.\n\n"
        f"**1️⃣ Орбитальные условия (РЕКОНСТРУКЦИЯ)**\n"
        f"• Исторические TLE без Space-Track недоступны команде\n"
        f"• Геометрия показана как реконструкция и НЕ входит в проверяемый прогноз\n\n"
        f"**2️⃣ Космическая погода (проверяемый прогноз из прошлого)**\n"
        f"• Источник: архив выпусков NOAA (копия в history_data.json)\n"
        f"• Отсечение информации: выпуски, опубликованные до {ds} 06:00 UTC\n"
        f"• [ПРОГНОЗ ТОГДА] Kp = {mkp}\n"
        f"• [ФАКТ, только для проверки] {desc}\n\n"
        f"**📊 ИТОГ:** Уровень риска {lvl}\n\n"
        f"📝 На момент планирования данные указывали на: {desc.lower()}"
    )
    bot.send_message(cid, txt, parse_mode="Markdown", reply_markup=get_back_kb())
    user_states.setdefault(cid, {})['step'] = 'done'

@bot.message_handler(func=lambda m: user_states.get(m.chat.id, {}).get('step') in ['analyze_input', 'compare_input', 'replay_input'])
def route_input(msg):
    step = user_states[msg.chat.id]['step']
    if step == 'analyze_input': handle_analyze(msg)
    elif step == 'compare_input': handle_compare(msg)
    elif step == 'replay_input': handle_replay(msg)

@bot.message_handler(commands=['refresh'])
def cmd_refresh(msg):
    bot.send_message(msg.chat.id, "🔄 Обновление данных...")
    data_parser.main()
    bot.send_message(msg.chat.id, "✅ Данные обновлены!", reply_markup=get_main_kb())

@bot.message_handler(commands=['mock_fail'])
def cmd_mock(msg):
    args = msg.text.split()
    if len(args) != 2:
        bot.reply_to(msg, "❌ Формат: `/mock_fail <tle|noaa|off>`", parse_mode="Markdown")
        return
    tgt = args[1].lower()
    st = data_parser.get_mock_state()
    if tgt == 'tle':
        st["mock_tle"] = True
        data_parser.save_mock_state(st)
        bot.reply_to(msg, "⚠️ **ВНИМАНИЕ:** Источник CelesTrak GP временно недоступен (имитация сбоя).")
    elif tgt == 'noaa':
        st["mock_noaa"] = True
        data_parser.save_mock_state(st)
        bot.reply_to(msg, "⚠️ **ВНИМАНИЕ:** Источник NOAA SWPC временно недоступен (имитация сбоя).")
    elif tgt == 'off':
        st["mock_tle"] = False
        st["mock_noaa"] = False
        data_parser.save_mock_state(st)
        bot.reply_to(msg, "✅ Все источники восстановлены.")
    else:
        bot.reply_to(msg, "❌ Неверная команда. Используйте: tle, noaa или off")

@bot.message_handler(commands=['best'])
def cmd_best(msg):
    args = msg.text.split()
    dur = 4
    if len(args) == 2:
        try: dur = int(args[1])
        except ValueError: pass
    if not (1 <= dur <= 8):
        bot.reply_to(msg, "❌ Длительность 1-8 часов. Пример: `/best 4`", parse_mode="Markdown")
        return
        
    d = get_data()
    if not d or d.get('space_weather', {}).get('status') != 'success':
        bot.reply_to(msg, "⚠️ Прогноз недоступен. Нажмите /refresh", reply_markup=get_refresh_kb())
        return
        
    tle = d.get('iss_orbit', {})
    fcs = d['space_weather']['data']['forecast_points']
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    base = (now + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    
    cands = []
    for h in range(24):
        s = base + datetime.timedelta(hours=h)
        e = s + datetime.timedelta(hours=dur)
        mk, bad, tot = 0.0, 0, 0
        for p in fcs:
            try:
                pdt = datetime.datetime.strptime(p['time_utc'], "%Y-%m-%d %H:%M UTC")
                if s <= pdt < e:
                    tot += 1
                    mk = max(mk, p['kp_numeric'])
                    if p['kp_numeric'] >= 5: bad += 1
            except: continue
        exp = max(1, round(dur / 3))
        if tot >= exp:
            cands.append({"start": s, "max_kp": mk, "bad": bad, "points": tot, "expected": exp})
            
    if not cands:
        bot.reply_to(msg, "⚠️ Недостаточно данных прогноза для поиска окна на 24 ч. Оценка неполная.", reply_markup=get_back_kb())
        return
        
    clusters = []
    for c in sorted(cands, key=lambda x: x['start']):
        key = (c['bad'], round(c['max_kp'], 1))
        if clusters and clusters[-1]['key'] == key and (c['start'] - clusters[-1]['last']) == datetime.timedelta(hours=1):
            clusters[-1]['last'] = c['start']
        else:
            clusters.append({'key': key, 'first': c['start'], 'last': c['start'],
                             'bad': c['bad'], 'max_kp': c['max_kp'],
                             'points': c['points'], 'expected': c['expected']})
                             
    clusters.sort(key=lambda cl: (cl['bad'], cl['max_kp'], cl['first']))
    top = clusters[:3]
    
    for cl in top:
        if tle.get('status') == 'success' and 'line1' in tle.get('data', {}):
            sh, saa = calc_orbit_flags(tle['data']['line1'], tle['data']['line2'], cl['first'], dur)
        else:
            sh, saa = 0, 0
        cl['shadow'] = sh
        cl['saa'] = saa
        
    medals = ["1️⃣", "2️⃣", "3️⃣"]
    lines = []
    for i, cl in enumerate(top):
        if cl['first'] == cl['last']:
            rng = fmt_date(cl['first'].strftime('%Y-%m-%d'), cl['first'].strftime('%H:%M'))
        else:
            rng = f"{fmt_date(cl['first'].strftime('%Y-%m-%d'), cl['first'].strftime('%H:%M'))} – {cl['last'].strftime('%H:%M')}"
        comp = min(100, round(cl['points'] / cl['expected'] * 100))
        lines.append(
            f"{medals[i]} **Начало: {rng} UTC**\n"
            f"   • [ВНЕШНИЙ ПРОГНОЗ] Kp: макс {cl['max_kp']:.1f}, интервалов Kp≥5: {cl['bad']}\n"
            f"   • [НАШ РАСЧЁТ] Тень: {cl['shadow']} мин, SAA: {cl['saa']} проходов\n"
            f"   • Полнота данных: {comp}%"
        )
        
    best_cl = top[0]
    if best_cl['first'] != best_cl['last']:
        verdict = (f"🏆 Рекомендация: начало в диапазоне {best_cl['first'].strftime('%H:%M')}…{best_cl['last'].strftime('%H:%M')} UTC "
                   f"(все старты диапазона эквивалентны по Kp). Выбран ранний старт: меньше давность прогноза, ниже неопределённость.")
    elif len(top) > 1 and top[1]['key'] == best_cl['key']:
        verdict = (f"⚖️ Варианты 1 и 2 равнозначны по Kp. Предпочтен ранний старт "
                   f"{best_cl['first'].strftime('%H:%M')} UTC (меньше неопределённость прогноза). "
                   f"Оснований считать один вариант безопаснее другого НЕТ.")
    else:
        verdict = (f"🏆 Рекомендация: начало {fmt_date(best_cl['first'].strftime('%Y-%m-%d'), best_cl['first'].strftime('%H:%M'))}. "
                   f"Обоснование: минимум интервалов Kp≥5 ({best_cl['bad']}) и минимум пика Kp ({best_cl['max_kp']:.1f}) среди кандидатов.")
    if best_cl['shadow'] > 0:
        verdict += f" Тень Земли {best_cl['shadow']} мин учтена как условие работ (освещённость), а не как опасность."
        
    txt = (
        f"🏆 **Поиск лучшего окна**\n"
        f"Горизонт поиска: 24 ч от {fmt_date(base.strftime('%Y-%m-%d'), base.strftime('%H:%M'))}\n"
        f"Длительность: {dur} ч.\n"
        f"Метод: [ВНЕШНИЙ ПРОГНОЗ] NOAA Kp + [НАШ РАСЧЁТ] орбита (тень/SAA).\n\n"
        + "\n\n".join(lines) + "\n\n"
        f"{verdict}\n\n"
        f"_Неопределённость: дискретность прогноза 3 ч; старты внутри диапазона эквивалентны и взаимозаменяемы._"
    )
    
    mk_kb = types.InlineKeyboardMarkup(row_width=1)
    for i, cl in enumerate(top):
        mk_kb.add(types.InlineKeyboardButton(
            f"{medals[i]} Анализировать окно: {cl['first'].strftime('%d.%m %H:%M')} UTC",
            callback_data=f"bestsel_{cl['first'].strftime('%Y-%m-%d')}_{cl['first'].strftime('%H:%M')}_{dur}"
        ))
    mk_kb.add(types.InlineKeyboardButton("🔙 Назад", callback_data="main_menu"))
    bot.reply_to(msg, txt, parse_mode="Markdown", reply_markup=mk_kb)

def bg_refresh():
    import time
    while True:
        try:
            time.sleep(3600)
            print(f"\n🔄 [Автообновление] {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            data_parser.main()
            print("✅ Данные успешно обновлены\n")
        except Exception as e:
            print(f"⚠️ Ошибка автообновления: {e}")

if __name__ == '__main__':
    print("🚀 EVA Guardian запускается...")
    print("📡 Загрузка свежих данных с источников...")
    try:
        data_parser.main()
        print("✅ Данные успешно загружены")
    except Exception as e:
        print(f"⚠️ Не удалось загрузить данные при старте: {e}")
        
    threading.Thread(target=bg_refresh, daemon=True).start()
    print("🔄 Фоновое обновление данных активировано (раз в час)")
    print("=" * 50)
    
    bot.infinity_polling(
        timeout=60,
        long_polling_timeout=60,
        skip_pending=True,
        none_stop=True,
        interval=2,
    )