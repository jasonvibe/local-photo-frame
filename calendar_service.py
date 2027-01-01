"""Shared on-disk preferences and local calendar for the two Surface listeners."""
from datetime import date, timedelta
from functools import lru_cache
import json
import logging
from pathlib import Path
import threading
import time
from urllib.request import urlopen

from flask import Blueprint, abort, jsonify, request
from lunar_python import Solar

from storage_utils import atomic_write_json, read_json_dict

logger = logging.getLogger(__name__)

api = Blueprint('calendar', __name__)
DATA = Path(__file__).resolve().parent / 'frame-data'
CITIES = {'中山南头':'22.722,113.293','深圳':'22.55,114.05','广州':'23.13,113.26','东莞':'23.02,113.75','佛山':'23.02,113.12',
          '珠海':'22.27,113.58','惠州':'23.11,114.42','中山':'22.52,113.39','香港':'22.32,114.17',
          '北京':'39.90,116.41','上海':'31.23,121.47','成都':'30.57,104.07','杭州':'30.27,120.15',
          '武汉':'30.59,114.31','南京':'32.06,118.80','重庆':'29.56,106.55','长沙':'28.23,112.94'}
DEFAULT = dict(theme='V', mode='mixed', layout='auto', fit='cover', city='中山南头',
               weather=True, lunar=True, almanac=True, festival=True, birthday=True,
               event=True, board=True, caption=True, motion=True, qr_mode='subtle',
               entries=[], version=0)
CHOICES = dict(theme=list('ABCDEFGIJKLMVWX'), mode=['mixed','photo','calendar'],
               layout=['auto','single','portrait'],fit=['cover','contain'],city=list(CITIES),
               qr_mode=['subtle','touch','hidden'])
OPTIONAL_KEYS = {'board', 'caption', 'motion', 'qr_mode'}
WEATHER_RETRY_COOLDOWN = 30
lock = threading.Lock()


def read(name):
    return read_json_dict(DATA / name, default={}, logger=logger)


def save(name, value):
    atomic_write_json(DATA / name, value)


def prefs():
    return {**DEFAULT, **read('preferences.json')}


def validate(data, fallback=None):
    if not isinstance(data, dict):
        abort(400)
    base = fallback if isinstance(fallback, dict) else DEFAULT
    result = {}
    for k, choices in CHOICES.items():
        if k in OPTIONAL_KEYS and k not in data:
            val = base.get(k, DEFAULT[k])
        else:
            val = data.get(k)
        if val not in choices:
            abort(400)
        result[k] = val
    for k, v in DEFAULT.items():
        if type(v) is bool:
            if k in OPTIONAL_KEYS and k not in data:
                val = bool(base.get(k, v))
            else:
                val = data.get(k)
                if type(val) is not bool:
                    abort(400)
            result[k] = val
    rows = data.get('entries')
    if not isinstance(rows, list) or len(rows)>200:
        abort(400)
    result['entries'] = []
    for row in rows:
        if not isinstance(row,dict) or row.get('type') not in ('birthday','event'):
            abort(400)
        title = row.get('title')
        if not isinstance(title,str) or not 1 <= len(title.strip()) <= 32:
            abort(400)
        try:
            day = date.fromisoformat(row['day'])
            if not 1901 <= day.year <= 2099:
                abort(400)
        except (KeyError, ValueError, TypeError):
            abort(400)
        result['entries'].append(dict(type=row['type'],title=title.strip(),day=day.isoformat(),
                                     yearly=row['type']=='birthday' or row.get('yearly') is True,
                                     lunar=row.get('lunar') is True))
    return result


@api.route('/api/frame', methods=['GET','POST'])
def preferences():
    if request.method == 'POST':
        data = request.get_json(silent=True)
        with lock:
            old = prefs()
            value = validate(data, fallback=old)
            if old['version'] != data.get('version'):
                return jsonify(message='配置已更新，请刷新后重试'),409
            value['version'] = old['version']+1
            save('preferences.json',value)
    response = jsonify(config=prefs(),cities=list(CITIES),screen=read('screen.json'))
    response.headers['Cache-Control'] = 'no-store'
    return response


@api.post('/api/frame/seen')
def seen():
    if request.remote_addr not in ('127.0.0.1','::1'):
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get('version')) is not int:
        abort(400)
    version = data['version']
    if version == prefs()['version']:
        save('screen.json', dict(version=version,at=int(time.time())))
    return '',204


def solar_date(day):
    return Solar.fromYmd(day.year,day.month,day.day)


@lru_cache(maxsize=4)
def calendar_for(today):
    solar = solar_date(today)
    lunar = solar.getLunar()
    festivals = []
    for offset in range(65):
        s = solar_date(today+timedelta(days=offset))
        l = s.getLunar()
        for label in [l.getJieQi(), *l.getFestivals(), *s.getFestivals()]:
            if label:
                festivals.append([label,offset])
        if len(festivals)>=3:
            break
    return dict(day=today.isoformat(),lunar=lunar.getMonthInChinese()+'月'+lunar.getDayInChinese(),
                year=lunar.getYearInGanZhi()+'年 · 属'+lunar.getYearShengXiao(),
                good=' '.join(lunar.getDayYi()[:3]),bad=' '.join(lunar.getDayJi()[:3]),
                festival=festivals)


def next_day(row,today):
    start = date.fromisoformat(row['day'])
    if not row['yearly'] or start >= today:
        return start
    if row['lunar']:
        from lunar_python import Lunar
        origin = solar_date(start).getLunar()
        for year in (solar_date(today).getLunar().getYear()+i for i in range(3)):
            for day in range(origin.getDay(),0,-1):
                try:
                    target = Lunar.fromYmd(year,abs(origin.getMonth()),day).getSolar()
                except Exception:
                    continue
                d = date(target.getYear(),target.getMonth(),target.getDay())
                if d >= today:
                    return d
                break
    for year in (today.year,today.year+1,today.year+2):
        try:
            target = start.replace(year=year)
        except ValueError:
            target = start.replace(year=year,day=28)
        if target >= today:
            return target
    return today


@api.get('/api/day')
def day_info():
    today = date.today()
    result = dict(calendar_for(today), birthday=[],event=[])
    for row in prefs()['entries']:
        remaining = (next_day(row,today)-today).days
        if remaining>=0:
            result[row['type']].append([row['title'],remaining])
    for key in ['birthday','event']:
        result[key].sort(key=lambda item:item[1])
    return jsonify(result)


weather_lock = threading.Lock()
attempts = {}


@api.get('/api/weather')
def weather():
    config = prefs()
    if not config['weather']:
        return jsonify({})
    city = config['city']
    lat,lon = CITIES[city].split(',')
    name = 'weather-'+lat+'-'+lon+'.json'
    cached = read(name)
    now = time.time()
    cached_at = cached.get('at', 0)
    if not isinstance(cached_at, (int, float)) or isinstance(cached_at, bool):
        cached_at = 0
    if now - cached_at < 1800 or not weather_lock.acquire(False):
        return jsonify(cached)
    try:
        if now-attempts.get(city,0)<WEATHER_RETRY_COOLDOWN:
            return jsonify(cached)
        attempts[city]=now
        url = (f'https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}'
               '&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code'
               '&daily=weather_code,temperature_2m_max,temperature_2m_min&timezone=Asia%2FShanghai&forecast_days=7')
        with urlopen(url,timeout=6) as response:
            data = json.load(response)
        current, daily = data['current'],data['daily']
        forecast = [[daily['time'][i],daily['weather_code'][i],round(daily['temperature_2m_max'][i]),
                     round(daily['temperature_2m_min'][i])] for i in range(7)]
        cached = dict(city=city,at=int(now),forecast=forecast,temp=round(current['temperature_2m']),
                      feel=round(current['apparent_temperature']),humidity=current['relative_humidity_2m'],
                      wind=current['wind_speed_10m'],code=current['weather_code'])
        save(name,cached)
    except (OSError,KeyError,TypeError,ValueError,IndexError) as exc:
        logger.warning('Weather refresh failed for %s: %s', city, exc)
    finally:
        weather_lock.release()
    return jsonify(cached)
