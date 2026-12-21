import requests
import json
import datetime
import re

OUTPUT_FILE = "space_data.json"
MOCK_FILE = "mock_state.json"
ISS_NORAD_ID = "25544"

# Прямые ссылки на источники (для отображения в боте)
CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php?CATNR=25544&FORMAT=tle"
NOAA_URL = "https://services.swpc.noaa.gov/text/3-day-forecast.txt"
NOAA_INFO_URL = "https://www.swpc.noaa.gov/products/3-day-forecast"

def get_utc_time():
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

def get_mock_state():
    try:
        with open(MOCK_FILE, 'r') as f:
            return json.load(f)
    except:
        return {"mock_noaa": False, "mock_tle": False, "last_success": {}}

def save_mock_state(state):
    with open(MOCK_FILE, 'w') as f:
        json.dump(state, f, indent=2)

def parse_tle_epoch(line1):
    try:
        epoch_str = line1[18:32].strip()
        year = int(epoch_str[0:2])
        year = 1900 + year if year > 56 else 2000 + year
        day_of_year = float(epoch_str[2:])
        date = datetime.datetime(year, 1, 1) + datetime.timedelta(days=day_of_year - 1)
        return date.strftime("%Y-%m-%d %H:%M UTC")
    except Exception as e:
        return "ERROR"

def fetch_iss_tle():
    mock_state = get_mock_state()
    fetch_time = get_utc_time()
    
    if mock_state.get("mock_tle"):
        return {"status": "error", "message": "Источник временно недоступен (имитация)", "fetch_time_utc": fetch_time}
    
    try:
        response = requests.get(CELESTRAK_URL, timeout=10)
        response.raise_for_status()
        lines = response.text.strip().split('\n')
        
        # Ищем строки TLE (начинаются с "1 " и "2 ")
        tle_lines = []
        name_line = ""
        
        for i, line in enumerate(lines):
            line = line.strip()
            if line.startswith('1 ') and len(line) >= 69:
                tle_lines.append(line)
                if i > 0:
                    name_line = lines[i-1].strip()
            elif line.startswith('2 ') and len(line) >= 69:
                tle_lines.append(line)
        
        if len(tle_lines) >= 2:
            line1 = tle_lines[0]
            line2 = tle_lines[1]
            name = name_line if name_line else "ISS (ZARYA)"
            epoch = parse_tle_epoch(line1)
            epoch_dt = datetime.datetime.strptime(epoch, "%Y-%m-%d %H:%M UTC")
            age_hours = round((datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - epoch_dt).total_seconds() / 3600, 2)
            
            result = {
                "status": "success",
                "source": "CelesTrak GP (TLE)",
                "source_url": CELESTRAK_URL,
                "fetch_time_utc": fetch_time,
                "data": {
                    "name": name,
                    "norad_id": ISS_NORAD_ID,
                    "line1": line1,
                    "line2": line2,
                    "epoch_utc": epoch,
                    "age_hours": age_hours
                }
            }
            mock_state["last_success"]["tle"] = fetch_time
            save_mock_state(mock_state)
            return result
        else:
            return {"status": "error", "message": f"Invalid TLE format. Found {len(tle_lines)} lines", "fetch_time_utc": fetch_time}
    except Exception as e:
        return {"status": "error", "message": str(e), "fetch_time_utc": fetch_time}

MONTHS = {'Jan':1,'Feb':2,'Mar':3,'Apr':4,'May':5,'Jun':6,'Jul':7,'Aug':8,'Sep':9,'Oct':10,'Nov':11,'Dec':12}

def fetch_noaa_forecast():
    mock_state = get_mock_state()
    fetch_time = get_utc_time()
    
    if mock_state.get("mock_noaa"):
        return {"status": "error", "message": "Источник NOAA временно недоступен (имитация)", "fetch_time_utc": fetch_time}
    
    try:
        response = requests.get(NOAA_URL, timeout=10)
        response.raise_for_status()
        text = response.text
        
        forecasts = []
        forecast_time = None
        dates = []
        
        lines = text.split('\n')
        
        # 1. Извлекаем время публикации
        for line in lines:
            if line.startswith(':Issued:'):
                forecast_time = line.replace(':Issued:', '').strip()
                break
        
        # 2. Ищем строку с датами (например: "              Sep 19       Sep 20       Sep 21")
        date_line_idx = -1
        for i, line in enumerate(lines):
            tokens = line.split()
            if len(tokens) >= 6:
                # Ищем паттерн: месяц число месяц число месяц число
                month_count = sum(1 for t in tokens if t in MONTHS)
                if month_count >= 3:
                    date_line_idx = i
                    # Извлекаем три даты
                    for j in range(len(tokens)):
                        if tokens[j] in MONTHS and j+1 < len(tokens):
                            try:
                                mon = MONTHS[tokens[j]]
                                day = int(tokens[j+1])
                                # Год берем из :Issued: строки
                                year_match = re.search(r':Issued:\s*(\d{4})', text)
                                year = int(year_match.group(1)) if year_match else datetime.datetime.now().year
                                dates.append((year, mon, day))
                            except:
                                continue
                    break
        
        # 3. Парсим строки с данными Kp (начиная со следующей строки после дат)
        if date_line_idx >= 0:
            for i in range(date_line_idx + 1, min(date_line_idx + 20, len(lines))):
                line = lines[i].strip()
                if not line:
                    continue
                
                # Паттерн: "00-03UT       2.33         1.67         1.67"
                if re.match(r'\d{2}-\d{2}UT', line):
                    parts = line.split()
                    if len(parts) >= 4:
                        # Извлекаем начало интервала (например, "00" из "00-03UT")
                        time_range = parts[0]
                        start_hour = int(time_range.split('-')[0])
                        
                        # Три значения Kp для трех дней
                        for day_idx, (year, month, day) in enumerate(dates[:3]):
                            kp_idx = 1 + day_idx
                            if kp_idx < len(parts):
                                try:
                                    kp_val = float(parts[kp_idx])
                                    time_str = f"{year:04d}-{month:02d}-{day:02d} {start_hour:02d}:00 UTC"
                                    forecasts.append({
                                        "time_utc": time_str,
                                        "kp_index": parts[kp_idx],
                                        "kp_numeric": kp_val
                                    })
                                except:
                                    continue
        
        forecasts.sort(key=lambda p: p['time_utc'])
        
        # Текущий Kp (последняя точка, время которой уже наступило)
        now_str = get_utc_time()[:16].replace('T', ' ')
        current_kp = None
        for p in forecasts:
            if p['time_utc'][:16] <= now_str:
                current_kp = p['kp_numeric']
        if current_kp is None and forecasts:
            current_kp = forecasts[0]['kp_numeric']
        
        print(f"Парсинг завершен: найдено {len(forecasts)} точек прогноза")
        if forecasts:
            print(f"Первая точка: {forecasts[0]}")
            print(f"Последняя точка: {forecasts[-1]}")
        
        result = {
            "status": "success",
            "source": "NOAA SWPC 3-Day Forecast",
            "source_url": NOAA_INFO_URL,
            "fetch_time_utc": fetch_time,
            "data": {
                "current_kp": current_kp if current_kp is not None else 0,
                "forecast_points": forecasts,
                "max_kp_in_forecast": max([f["kp_numeric"] for f in forecasts], default=0),
                "forecast_issued": forecast_time or "Unknown"
            }
        }
        mock_state["last_success"]["noaa"] = fetch_time
        save_mock_state(mock_state)
        return result
    except Exception as e:
        print(f"NOAA error: {e}")
        import traceback
        traceback.print_exc()
        return {"status": "error", "message": str(e), "fetch_time_utc": fetch_time}
def main():
    tle_data = fetch_iss_tle()
    weather_data = fetch_noaa_forecast()
    final_report = {
        "generated_at_utc": get_utc_time(),
        "iss_orbit": tle_data,
        "space_weather": weather_data,
        "disclaimer": "Сервис является исследовательским прототипом. Решение о допуске к ВКД принимают уполномоченные специалисты."
    }
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(final_report, f, indent=2, ensure_ascii=False)
    print(f"Saved to {OUTPUT_FILE}")
    print(f"TLE status: {tle_data.get('status')}")
    print(f"Weather status: {weather_data.get('status')}")

if __name__ == "__main__":
    main()