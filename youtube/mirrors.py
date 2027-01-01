import os
import sys
import re
import json
import time
from datetime import datetime, timezone
import base64
import ssl

import urllib.request
import urllib.parse
import urllib.error

import cachetools.func

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import settings
import youtube.cookies as cookies_module
from youtube import util
from youtube.yt_data_extract import (extract_int, conservative_update,
    update_format_with_type_info, multi_get, deep_get, _formats)

FALLBACK_PIPED = []
FALLBACK_PIPED_ONION = []
PIPED_INSTANCES_API = 'https://piped-instances.kavin.rocks/'

FALLBACK_INVIDIOUS = []
FALLBACK_INVIDIOUS_ONION = []
INVIDIOUS_INSTANCES_API = 'https://api.invidious.io/instances.json'

LIVE_SOURCES = {
    'piped': 'https://raw.githubusercontent.com/jayxdcode/piped-instances/main/public/minimal.json',
    'invidious': 'https://raw.githubusercontent.com/train233kei/invidious-watch/main/instances.json',
}

GITHUB_SOURCES = {
    'piped': 'https://raw.githubusercontent.com/TeamPiped/documentation/main/content/docs/public-instances/index.md',
    'invidious': '',
}

INSTANCES_AUTH = {'invidious': {}, 'piped': {}}


# def fetch_url(url, method='GET', headers={}, data=None, timeout=10.0):
    # DEFAULT_UA = 'Mozilla/5.0'
    # headers.update({'User-Agent': DEFAULT_UA})
    # if data is not None:
        # method = 'POST'
        # if isinstance(data, str): data = data.encode('utf-8')
        # elif not isinstance(data, bytes): data = urllib.parse.urlencode(data).encode('utf-8')
    # req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # ctx = ssl.create_default_context()
    # try:
        # with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            # return resp.status, resp.read()
    # except urllib.error.HTTPError as e:
        # return e.code, b''
    # except Exception as e:
        # return 0, b''


def fetch_url_(*args, **kwargs):
    try: response = util.fetch_url(*args, **kwargs)
    except util.FetchError as e: return e.code, b''
    except Exception as e: raise
        # print(e)
        # return 0, b''
    return 200, response


@cachetools.func.lru_cache(maxsize=1)
def get_instances_auth():
    yt_mirrors_auth_file = os.path.join(settings.players_cache_dir, 'yt_mirrors_auth.json')
    if not os.path.exists(settings.players_cache_dir):
        os.makedirs(settings.players_cache_dir)
    if os.path.isfile(yt_mirrors_auth_file):
        with open(yt_mirrors_auth_file, 'r') as file:
            yt_mirrors_auth = json.loads(file.read()) or INSTANCES_AUTH
    return yt_mirrors_auth


@cachetools.func.ttl_cache(maxsize=10, ttl=10*60)
def get_sid_cookies(domain):
    cookies = cookies_module.get_cookies(domain) or {}
    sid = cookies.get('SID')
    return sid

@cachetools.func.ttl_cache(maxsize=10, ttl=10*60)
def get_piped_host_cookies(domain):
    cookies = cookies_module.get_cookies(domain) or {}
    special_cookies = []
    for name, value in cookies.items():
        if name in ["__Host-edge_check", '__Host-edge_pass']:
            special_cookies.append(name + '=' + value)
    cookies_str = '; '.join(special_cookies)
    return cookies_str


def generate_instance_api_headers(instance_type, instance, additional_headers=(), update_headers_with=()):
    additional_headers = dict(additional_headers)
    update_headers_with = dict(update_headers_with)

    instance_headers = {}

    client_xhr_headers = {
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.5',
        'User-Agent': util.desktop_user_agent,
        'Origin': 'https://' + instance,}
    if instance_type == 'invidious':
        if INSTANCES_AUTH.get(instance_type, {}).get(instance, {}).get('api_token'):
            instance_headers['X-Invidious-Token'] = INSTANCES_AUTH[instance_type][instance].get('api_token')
        elif cookies_module.is_set_up():
            sid = get_sid_cookies(instance)
            if sid:
                instance_headers['Cookie'] = f'SID={sid}'
                instance_headers['Authorization'] = f'Bearer {sid}'
        elif INSTANCES_AUTH.get(instance_type, {}).get(instance):
            invidious_user = INSTANCES_AUTH[instance_type][instance].get('username')
            invidious_pass = INSTANCES_AUTH[instance_type][instance].get('password')
            if invidious_user and invidious_pass:
                auth_str = f'{invidious_user}:{invidious_pass}'
                sid = base64.b64encode(auth_str.encode()).decode()
                instance_headers['Authorization'] = f'Basic {sid}'

    elif instance_type == 'piped':
        if cookies_module.is_set_up():
            cookies_str = get_piped_host_cookies(instance)
            if cookies_str:
                instance_headers['Cookie'] = cookies_str

    else: raise ValueError(f'Unavailable user agent: {ua_platform}')

    client_xhr_headers = util.merge_dicts(client_xhr_headers, instance_headers, additional_headers)
    client_xhr_headers = {**client_xhr_headers, **update_headers_with}
    return util.filter_dict(client_xhr_headers)


@cachetools.func.ttl_cache(maxsize=1, ttl=10*60)
def get_invidious_instances(instance_type='https'):
    global FALLBACK_INVIDIOUS
    global FALLBACK_INVIDIOUS_ONION
    candidates = []
    headers = {
        'Accept': 'application/json',
        'Accept-Language': 'en-US,en;q=0.9',
    }

    # mirrors from settings
    for m in settings.invidious_api_mirrors.split(';'):
        if m not in ['', ' ', ',', ';', ':']:
            candidates.append(m.strip().lower().replace('https://', '').replace('http://', ''))

    # mirrors from live source
    if len(candidates) == 0:
        status, response = fetch_url_(LIVE_SOURCES['invidious'], headers=headers, timeout=8.0)
        try: content = json.loads(response.decode('utf-8', 'ignore'))
        except: content = {}
        video = ((content.get('endpoints') or {}).get('video') or {})
        for url in (video.get('working_instances') or []):
            if instance_type == 'https' and isinstance(url, str) and url.startswith('http'):
                candidates.append(url.rstrip('/'))
            elif instance_type == 'onion' and isinstance(url, str) and url.endswith('onion'):
                candidates.append(url.rstrip('/'))

    # mirrors from instances api
    if len(candidates) == 0:
        status, response = fetch_url_(INVIDIOUS_INSTANCES_API + '?sort_by=health', headers=headers, timeout=8.0)
        try:
            try: content = json.loads(response.decode('utf-8', 'ignore'))
            except: content = {}
            for item in (content if isinstance(content, list) else []):
                if not (isinstance(item, list) and len(item) == 2): continue
                name, meta = item
                if not isinstance(meta, dict) or not meta.get('api'): continue
                # if meta.get('type') != 'https' or meta.get('cors') is False: continue
                health = (meta.get('monitor') or {}).get('uptime')
                if health is not None and float(health) < 70: continue
                api_url = str(meta.get('uri') or '').rstrip('/')
                if instance_type == 'https' and api_url.startswith('http') and name not in candidates:
                    candidates.append(name)
                elif instance_type == 'onion' and api_url.endswith('onion') and name not in candidates:
                    candidates.append(name)
        except Exception as e: print('Error: failed to get invidious instances', e)

    # mirrors from FALLBACK_INVIDIOUS, FALLBACK_INVIDIOUS_ONION global variables
    if len(candidates) == 0:
        candidates.extend(FALLBACK_INVIDIOUS if instance_type == 'https' else FALLBACK_INVIDIOUS_ONION)

    candidates = [c.replace('https://', '').replace('http://', '') for c in candidates]
    return list(dict.fromkeys(candidates))


@cachetools.func.ttl_cache(maxsize=1, ttl=10*60)
def get_piped_instances(instance_type='https'):
    global FALLBACK_PIPED
    global FALLBACK_PIPED_ONION
    candidates = []
    headers = {
        'Accept': 'application/json',
        'Accept-Language': 'en-US,en;q=0.9',
    }

    # mirrors from settings
    for m in settings.piped_api_mirrors.split(';'):
        if m not in ['', ' ', ',', ';', ':']:
            candidates.append(m.strip().lower().replace('https://', '').replace('http://', ''))

    # api unavailable
    # mirrors from instances api
    # status, response = fetch_url_(PIPED_INSTANCES_API, headers=headers, timeout=8.0)
    # try:
        # try: content = json.loads(response.decode('utf-8', 'ignore'))
        # except: content = {}
        # for i in (content if isinstance(content, list) else []):
            # if not isinstance(i, dict): continue
            # api_url = str(i.get('api_url', '')).strip().rstrip('/')
            # uptime = item.get('uptime_24h')
            # if not (uptime is None or float(uptime) >= 70): continue
            # if instance_type == 'https' and api_url.startswith('https'):
                # candidates.append(api_url)
            # elif instance_type == 'onion' and api_url.endswith('onion'):
                # candidates.append(api_url)
    # except Exception as e: print('Error: failed to get piped instances from api', e)

    # mirrors from live source
    if len(candidates) == 0:
        status, response = fetch_url_(LIVE_SOURCES['piped'], headers=headers, timeout=8.0)
        try: content = json.loads(response.decode('utf-8', 'ignore'))
        except: content = {}
        for row in (content.get('instances') or []):
            api = str((row or {}).get('api_url') or '').strip().rstrip('/')
            if instance_type == 'https' and api.startswith('http') and row.get('isLatest') is not False:
                candidates.append(api)
            elif instance_type == 'onion' and api.endswith('onion') and row.get('isLatest') is not False:
                candidates.append(api)

    # mirrors from github source
    if len(candidates) == 0:
        status, response = fetch_url_(GITHUB_SOURCES['piped'], timeout=8.0)
        try:
            content = response.decode('utf-8', 'ignore')
            for match in re.findall(r'https://[a-zA-Z0-9.-]*piped[a-zA-Z0-9.-]*', content):
                cleaned = match.rstrip('/')
                if 'api' in cleaned or 'pipedapi' in cleaned: candidates.append(cleaned)
        except Exception as e: print('Error: failed to get piped instances from github', e)

    # mirrors from FALLBACK_PIPED, FALLBACK_PIPED_ONION global variables
    if len(candidates) == 0:
        candidates.extend(FALLBACK_PIPED if instance_type == 'https' else FALLBACK_PIPED_ONION)

    candidates = [c.replace('https://', '').replace('http://', '') for c in candidates]
    return list(dict.fromkeys(candidates))


def call_invidious_api(instance, client_name, api, data, headers={}): # api for videos is: 'videos'
    headers.update(generate_instance_api_headers('invidious', instance))
    if any(key in headers for key in ['X-Invidious-Token', 'Cookie', 'Authorization']):
        headers['Referer'] = 'https://' + instance + '/watch?v=' + data.get('videoId')
    videoId = data.get('videoId')
    url = 'https://' + instance + '/api/v1/' + api + '/' + videoId
    status, response = fetch_url_(url, headers=headers, timeout=8.0)
    return status, response

def call_piped_api(instance, client_name, api, data, headers={}): # api for videos is: 'streams'
    headers.update(generate_instance_api_headers('piped', instance))
    if any(key in headers for key in ['Cookie', 'Authorization']):
        headers['Referer'] = 'https://' + instance + '/watch?v=' + data.get('videoId')
    videoId = data.get('videoId')
    url = 'https://' + instance + '/' + api + '/' + videoId
    status, response = fetch_url_(url, headers=headers, timeout=8.0)
    return status, response


def check_instances(instance, instances_type, client_name, api, data, headers={}):
    mirror_info = {}
    verified = False
    required_fields = []
    if instances_type == 'invidious':
        t0 = time.monotonic()
        status, response = call_invidious_api(instance, client_name, api, data, headers)
        latency_ms = int((time.monotonic() - t0) * 1000)
        required_fields = ['adaptiveFormats', 'formatStreams']
    elif instances_type == 'piped':
        t0 = time.monotonic()
        status, response = call_piped_api(instance, client_name, api, data, headers)
        latency_ms = int((time.monotonic() - t0) * 1000)
    try: mirror_info = json.loads(response.decode('utf-8'))
    except: mirror_info = {}
    api_reachable = True if (status == 200 and response) else False
    verified = all(field in mirror_info for field in required_fields)
    return {
        'url': instance,
        'verified': verified,
        'api_reachable': api_reachable,
        'latency_ms': latency_ms if (verified or api_reachable) else 9999,
    }

def generate_available_instances_stats():
    piped_instances = get_piped_instances()
    invidious_instances = get_invidious_instances()
    videoId = '60ItHLz5WEA'

    print(f'Try piped instances: {piped_instances}')
    print(f'Try invidious instances: {invidious_instances}')

    def get_futures_result(futures):
        results = []
        for f in as_completed(futures):
            try:result = f.result()
            except Exception as e:
                print(f)
                result = None
            if result is not None: results.append(result)
        return results

    def good_instance(items, fallback_items):
        selected = []
        for i in items:
            if i['verified'] or i['api_reachable']:
                selected.append({'url': i['url'], 'verified': i['verified'], 'latency_ms': i['latency_ms'],})
        # if len(selected) < 2:
            # existing = {s['url'] for s in selected}
            # for url in fallback_items:
                # if url not in existing:
                    # selected.append({'url': url, 'verified': False, 'latency_ms': 9999})
                # if len(selected) >= 6: break
        return selected

    print('Checking Piped and Invidious instances...')
    with ThreadPoolExecutor(max_workers=10) as pool:
        piped_futures = [pool.submit(check_instances, c, 'piped', '', 'streams', {'videoId': videoId}) for c in piped_instances]
        inv_futures = [pool.submit(check_instances, c, 'invidious', '', 'videos', {'videoId': videoId}) for c in invidious_instances]

        # slow
        ##### piped_results = [f.result() for f in as_completed(piped_futures)]
        ##### inv_results = [f.result() for f in as_completed(inv_futures)]

        piped_results = get_futures_result(piped_futures)
        inv_results = get_futures_result(inv_futures)

    # Sort verified first, then fastest latency
    piped_results.sort(key=lambda x: (not x['verified'], not x['api_reachable'], x['latency_ms']))
    inv_results.sort(key=lambda x: (not x['verified'], not x['api_reachable'], x['latency_ms']))

    piped_selected = good_instance(piped_results, FALLBACK_PIPED)
    inv_selected = good_instance(inv_results, FALLBACK_INVIDIOUS)
    output = {
        'schema_version': 1,
        'updated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'probe_video_id': videoId,
        'piped_instances': piped_selected,
        'invidious_instances': inv_selected,
    }
    serialized = json.dumps(output, indent=4, ensure_ascii=False) + '\n'

    # store results
    yt_mirrors_stats = os.path.join(settings.players_cache_dir, 'yt_mirrors_stats.json')
    if not os.path.exists(settings.players_cache_dir): os.makedirs(settings.players_cache_dir)
    with open(yt_mirrors_stats, 'w') as file: file.write(serialized)
    print(serialized)

# def _proxied(instances_type, instance, fmt, vid):
    # if instances_type == 'invidious':
        ## Invidious fetches from googlevideo and honours Range.
        # itag = fmt.get('itag') or ''
        # return f'{base}/latest_version?id={videoId}&itag={itag}&local=true'
    # return fmt.get('url') or ''


def get_video(instances, instances_type, client_name, api, data, headers={}):
    # documentation https://docs.invidious.io/api/
    # /api/v1/videos/:id
    # /api/v1/captions/:id

    mirror_info = {}
    required_fields = []
    good_instance = None
    for instance in instances:
        if instances_type == 'invidious':
            status, response = call_invidious_api(instance, client_name, 'videos', data, headers)
            required_fields = ['adaptiveFormats', 'formatStreams']
        elif instances_type == 'piped':
            status, response = call_piped_api(instance, client_name, 'streams', data, headers)
        else: break
        try: mirror_info = json.loads(response.decode('utf-8'))
        except: mirror_info = {}
        if all(field in mirror_info for field in required_fields):
            good_instance = instance
            break
        else: mirror_info = {}

    if mirror_info and instances_type == 'invidious' and isinstance(mirror_info, dict):
        player_response = {
            'streamingData': {
                'adaptiveFormats': mirror_info.get('adaptiveFormats'),
                'formats': mirror_info.get('formatStreams'),
            }
        }
        extract_invidious_formats(mirror_info, player_response)
        info_update(mirror_info, good_instance)

    if not mirror_info:
        mirror_info = {'formats': []}

    return mirror_info


def extract_invidious_formats(mirror_info, player_response):
    streaming_data = player_response.get('streamingData', {})
    yt_formats = streaming_data.get('formats', []) + streaming_data.get('adaptiveFormats', [])

    mirror_info['formats'] = []
    for yt_fmt in yt_formats:
        fmt = {}
        itag = yt_fmt.get('itag')

        cipher = dict(urllib.parse.parse_qsl(multi_get(yt_fmt,
            'cipher', 'signatureCipher', default='')))
        fmt['url'] = cipher.get('url') if cipher else yt_fmt.get('url')
        if fmt['url']:
            url_parts = urllib.parse.urlparse(fmt['url'])
            parsed_url = urllib.parse.parse_qs(url_parts.query)
            for key in ('alr', 'issuer', 'ytid'):
                if key in parsed_url:
                    del parsed_url[key]
            fmt['url'] = urllib.parse.urlunparse(url_parts._replace(
                query=urllib.parse.urlencode(parsed_url, doseq=True)))
        else: parsed_url = {}
        fmt['s'] = yt_fmt.get('s')
        fmt['sp'] = yt_fmt.get('sp')

        fmt['itag'] = itag
        fmt['ext'] = None
        fmt['audio_bitrate'] = None
        fmt['bitrate'] = int(yt_fmt.get('bitrate', 0))
        fmt['acodec'] = None
        fmt['vcodec'] = None
        fmt['width'] = int(yt_fmt.get('width') or yt_fmt.get('size', '360x360').split('x')[0]) or None
        fmt['height'] = int(yt_fmt.get('height') or yt_fmt.get('size', '360x360').split('x')[1]) or None
        fmt['file_size'] = (parsed_url.get('clen') or [''])[0]
        fmt['audio_sample_rate'] = extract_int(yt_fmt.get('audioSampleRate'))
        fmt['duration_ms'] = (parsed_url.get('dur') or [''])[0].replace('.', '')
        fmt['fps'] = yt_fmt.get('fps')
        fmt['init_range'] = yt_fmt.get('init')
        fmt['index_range'] = yt_fmt.get('index')
        fmt['audio_track'] = 'undefined'
        for key in ('init_range', 'index_range'):
            if fmt[key]:
                fmt[key] = {'start': int(fmt[key].split('-')[0]), 'end': int(fmt[key].split('-')[1])}
        update_format_with_type_info(fmt, yt_fmt)

        # update with information from big table
        hardcoded_itag_info = _formats.get(str(itag), {})
        for key, value in hardcoded_itag_info.items():
            conservative_update(fmt, key, value) # prefer info from Youtube
        fmt['quality'] = hardcoded_itag_info.get('height')
        conservative_update(
            fmt, 'quality',
            extract_int(yt_fmt.get('quality'), whole_word=False)
        )
        conservative_update(
            fmt, 'quality',
            extract_int(yt_fmt.get('qualityLabel'), whole_word=False)
        )

        # need clen for uni_sources
        if itag in [18]: fmt['clen'] = urllib.parse.parse_qs(urllib.parse.urlparse(fmt['url']).query).get('clen')

        mirror_info['formats'].append(fmt)

        if not mirror_info.get('__mirror_urls_client_name'):
            mirror_info['__mirror_urls_client_name'] = parsed_url.get('c')

    # get ip address
    if mirror_info['formats']:
        query_string = (mirror_info['formats'][0].get('url') or '?').split('?')[1]
        mirror_info['ip_address'] = deep_get(
            urllib.parse.parse_qs(query_string), 'ip', 0)
    else:
        mirror_info['ip_address'] = None


def info_update(mirror_info, instance):
    # invidious available fields
    # ['type', 'title', 'videoId', 'videoThumbnails', 'storyboards', 'description', 'descriptionHtml', 'published','publishedText', 'keywords', 'viewCount', 'likeCount', 'dislikeCount', 'paid', 'premium', 'isFamilyFriendly', 'allowedRegions', 'genre', 'genreUrl', 'author', 'authorId', 'authorUrl', 'authorVerified', 'authorThumbnails', 'subCountText', 'lengthSeconds', 'allowRatings', 'rating', 'isListed', 'liveNow', 'isPostLiveDvr', 'isUpcoming', 'aiMade', 'paidPromotion', 'endCards', 'hlsUrl', 'dashUrl', 'adaptiveFormats', 'formatStreams', 'captions', 'recommendedVideos']

    for i in mirror_info.get('videoThumbnails', []):
        i['url'] = i['url'].replace(instance, 'i.ytimg.com')
    for key in ['hlsUrl', 'dashUrl']:
        if key in mirror_info: mirror_info[key] = mirror_info[key].replace(instance, 'www.youtube.com')
    for key in ['authorThumbnails']:
        if key in mirror_info: mirror_info[key] = []
    for c in mirror_info['captions']:
        c['url'] = ''
    for key in ['paid', 'premium', 'isFamilyFriendly', 'genre', 'genreUrl',
        'authorVerified', 'allowRatings', 'rating', 'isListed', 'isPostLiveDvr',
        'aiMade', 'paidPromotion', 'recommendedVideos', 'endCards',
        'adaptiveFormats', 'formatStreams']:
        if key in mirror_info: del mirror_info[key]


def update_info_with_invidious(info, mirror_info):
    if not mirror_info['formats']: return
    similar_kv = {
        'id':'videoId',
        'title': 'title',
        'like_count': 'likeCount',
        # 'dislike_count': 'dislikeCount',
        'view_count': 'viewCount',
        'author': 'author',
        'author_id': 'authorId',
        'description': 'descriptionHtml',
        'duration': 'lengthSeconds',
        'ip_address': 'ip_address',
        'formats': 'formats',
        'hls_manifest_url': 'hlsUrl',
        'dash_manifest_url': 'dashUrl',
    }
    for k1,k2 in similar_kv.items():
        if (k1 in info and k2 in mirror_info) and (not info[k1] and mirror_info[k2]):
            info[k1] = mirror_info[k2]

    info['automatic_caption_languages'] = [caption['language_code'] for caption in mirror_info['captions']]
    info['time_published'] = datetime.fromtimestamp(mirror_info['published']).strftime('%Y-%m-%dT%H:%M:%S')
    if not info['author_url']: info['author_url'] = 'https://www.youtube.com' + mirror_info['authorUrl']

    info['player_urls_missing'] = info['age_restricted'] = False
    info['playability_error'] = info['playability_status'] = ''
    info['error'] = None

    info['urls_ready'] = True
    info['hls_formats'] = []
    info['invidious_used'] = info['invidious_reload_button'] = info['tor_bypass_used'] = False


