#!/usr/bin/env python3
"""Fetch the A-team home schedule and published Sollentuna lineups. Stdlib only."""
import argparse
import csv
from datetime import datetime, timedelta
import html
import io
import json
from pathlib import Path
import re
import time
from urllib.request import Request, urlopen
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo
from match_times import due_checkpoint, daily_schedule_due, merge_schedule

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'u18/data.json'
BASE = 'https://stats.swehockey.se'
SERIES_IDS = {'old': '21274', 'continuation': '22542'}
SCHEDULE = BASE + '/ScheduleAndResults/Schedule/22542'


def series_id(game):
    return SERIES_IDS['continuation' if 'fortsättning' in game.get('competition', '').casefold() else 'old']
SCREEN_URL = 'https://raw.githubusercontent.com/SollentunaHC/matchskarm/main/nyindex_tizen.html'
TEAM = 'Sollentuna HC'


class MatchUnavailable(ValueError):
    pass


def text(markup):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', markup)).split()).lstrip('\ufeff')


def download(url):
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={'User-Agent': 'SollentunaHC-matchskarm/1.0'}), timeout=35) as response:
                return response.read().decode('utf-8-sig')
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def parse_csv(content):
    rows = list(csv.reader(io.StringIO(content.lstrip('\ufeff')), delimiter=';'))
    rows = [row for row in rows if any(value.strip() for value in row)]
    if not rows:
        raise ValueError('Empty CSV')
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', rows[0][0].strip()):
        headers = ['Speldatum', 'Tid', 'Veckodag', 'Matchnr', 'Omgång', 'Hemma', 'Borta', 'Arena', 'Serie', 'Resultat', 'Publik', 'Information']
        data_rows = rows
    else:
        headers = [value.strip() for value in rows[0]]
        data_rows = rows[1:]
    required = {'Speldatum', 'Tid', 'Matchnr', 'Hemma', 'Borta', 'Arena', 'Serie'}
    if not required.issubset(headers):
        raise ValueError('CSV headers changed; expected Speldatum, Tid, Matchnr, Hemma, Borta, Arena, Serie')
    games = []
    for values in data_rows:
        row = {key: (values[i] if i < len(values) else '').strip() for i, key in enumerate(headers)}
        if not re.search(r'u18(?:h|\s+herr)?\s+allettan.*(?:ostra|östra)', row['Serie'], re.I) or TEAM not in (row['Hemma'], row['Borta']):
            continue
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', row['Speldatum']) or not re.fullmatch(r'\d{2}:\d{2}', row['Tid']):
            raise ValueError('Invalid date or time in U18 Allettan CSV row')
        datetime.strptime(row['Speldatum'] + ' ' + row['Tid'], '%Y-%m-%d %H:%M')
        if not re.fullmatch(r'\d+', row['Matchnr']):
            raise ValueError('Missing or invalid Matchnr in U18 Allettan CSV row')
        game_id = next((row[key] for key in ['GameID', 'GameId', 'gameId', 'SwehockeyID'] if row.get(key)), None)
        if game_id and not re.fullmatch(r'\d+', game_id):
            raise ValueError('Invalid GameID in CSV')
        series = re.sub(r'\[[0-9]+\]', '', row['Serie'])
        series = re.sub(r'\s*,\s*(?:Stockholms Ishockeyförbund|Region Öst)\s*', '', series, flags=re.I).strip()
        games.append({'date': row['Speldatum'], 'time': row['Tid'], 'home': row['Hemma'],
                      'away': row['Borta'], 'venue': row['Arena'], 'matchNumber': row['Matchnr'],
                      'competition': series, 'gameId': game_id})
    if not games:
        raise ValueError('No Sollentuna U18 Allettan games found in CSV')
    return sorted(games, key=lambda game: (game['date'], game['time']))


def screen_config(source):
    def variable(name):
        match = re.search(r'\b(?:var|const|let)\s+' + name + r'\s*=\s*[\"\']([^\"\']+)[\"\']', source)
        if not match or not match[1].startswith('https://'):
            raise ValueError('Missing screen configuration: ' + name)
        return match[1]
    mapping = re.search(r'\bSWEHOCKEY_ID_MAP\s*=\s*\{(.*?)\}', source, re.S)
    known_ids = dict(re.findall(r'[\"\'](\d+)[\"\']\s*:\s*[\"\'](\d+)[\"\']', mapping[1])) if mapping else {}
    return {'csv': variable('CSV_URL'), 'live': variable('LIVE_RESULT_PROXY'),
            'check': variable('MATCH_CHECK_URL'), 'knownIds': known_ids}


def resolve_worker_game_id(game, config):
    # Same direct-ID fallback and query fields as loadLiveResult() in nyindex_tizen.html.
    direct = game.get('gameId') or config['knownIds'].get(game['matchNumber'])
    values = {'match': direct or game['matchNumber'], 'series': game.get('competition', '')}
    if not direct:
        values.update(date=game['date'], home=game['home'], away=game['away'])
    values['nocache'] = str(int(time.time() * 1000))
    url = urlsplit(config['live'])
    query = dict(parse_qsl(url.query))
    query.update(values)
    result = json.loads(download(urlunsplit((url.scheme, url.netloc, url.path, urlencode(query), ''))))
    if result.get('error'):
        if str(result['error']).startswith('Hittade inte '):
            raise MatchUnavailable(str(result['error']))
        raise ValueError('Existing worker: ' + str(result['error']))
    game_id = str(result.get('gameId', ''))
    if not re.fullmatch(r'\d+', game_id):
        raise ValueError('Existing worker returned no gameId')
    for key, expected in [('scheduledDate', game['date']), ('homeTeam', game['home']), ('awayTeam', game['away'])]:
        actual = result.get(key)
        if actual and text(str(actual)).casefold() != text(expected).casefold():
            raise ValueError('Worker game does not match CSV: ' + key)
    return game_id


def resolve_schedule_game_id(game):
    group_id = series_id(game)
    markup = download(BASE + '/ScheduleAndResults/Schedule/' + group_id)
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', markup, re.S | re.I):
        if not re.search(r'title=["\']' + re.escape(game['matchNumber']) + r'["\']', row):
            continue
        if game['home'] not in text(row) or game['away'] not in text(row):
            raise ValueError('Schedule match identity does not match CSV')
        ids = set(re.findall(r'/Game/(?:Events|LineUps|GamePreview)/(\d+)', row))
        if len(ids) == 1:
            return ids.pop()
    # Unplayed games may only have their GameID on today's Live page.
    if game['date'] == datetime.now(ZoneInfo('Europe/Stockholm')).date().isoformat():
        live = download(BASE + '/ScheduleAndResults/Live/' + group_id)
        if not re.search(r'Last update:.*?' + re.escape(game['date']), text(live)):
            raise MatchUnavailable('Live page is not dated for this match')
        # A match in progress no longer displays the scheduled time. Restrict
        # matching to one live card and verify the full identity on LineUps.
        ids = set()
        for block in live.split('<div class="row d-flex d-sm-none">')[1:]:
            label = text(block).casefold()
            home, away = game['home'].casefold(), game['away'].casefold()
            if home in label and away in label and label.index(home) < label.index(away):
                ids.update(re.findall(r'/Game/Events/(\d+)', block, re.I))
        if len(ids) == 1:
            return ids.pop()
    raise MatchUnavailable('Match-ID är ännu inte tillgängligt i Swehockeys spelschema eller Live.')


def resolve_game_id(game, config):
    if game.get('gameId'):
        return game['gameId']
    try:
        return resolve_worker_game_id(game, config)
    except Exception as worker_error:
        print('Worker lookup failed; trying Swehockey directly:', worker_error)
        return resolve_schedule_game_id(game)


def check_future_game(game, config):
    # Same requestFutureMatchCheck() call as the screen; future games need no scoreboard yet.
    values = {'date': game['date'], 'time': game['time'], 'home': game['home'],
              'away': game['away'], 'series': game.get('competition', ''),
              'nocache': str(int(time.time() * 1000))}
    url = urlsplit(config['check'])
    result = json.loads(download(urlunsplit((url.scheme, url.netloc, url.path, urlencode(values), ''))))
    if result.get('ok') is not True:
        raise MatchUnavailable(str(result.get('error') or 'Matchen kunde inte verifieras på Swehockey ännu.'))


def parse_lineup(markup):
    # Team headings occur after the scoreboard. Select the Sollentuna table explicitly.
    heading = re.search(r'<h3[^>]*>\s*Sollentuna HC\s*\([^<]*\)\s*</h3>', markup, re.I)
    if not heading:
        return None
    section = markup[heading.end():]
    # U20 has a nested coach table before the players. Stop at the next team
    # heading, not at the first closing table.
    section = re.split(r'<h3\b', section, maxsplit=1, flags=re.I)[0]
    lines = {str(i): {'forwards': [], 'defenders': []} for i in range(1, 5)}
    goalies = []
    extras = []
    group = None
    first_row = False
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', section, re.S | re.I):
        label = re.search(r'([1-4])(?:st|nd|rd|th) Line', row)
        if label:
            group = label[1]
            first_row = True
        elif 'Extra Players' in row:
            group = 'extras'
        elif 'Goalies' in row:
            group = 'goalies'
        players = []
        for raw in re.findall(r'<div\b[^>]*class="lineUpPlayer[^\"]*"[^>]*>(.*?)</div>', row, re.S | re.I):
            player = re.fullmatch(r'(\d+)\.\s*(.+?),\s*(.+)', re.sub(r'\s*\((?:LW|RW|CE|LD|RD|D|F|G)\)\s*$', '', text(raw)))
            if not player:
                raise ValueError('Unrecognized player entry')
            players.append({'number': player[1], 'lastName': player[2], 'firstName': player[3]})
        if group == 'extras':
            extras.extend(players)
        elif group == 'goalies':
            goalies.extend(players)
        elif group and players:
            # Three wide cells are forwards; two wide cells are defenders.
            # Away teams list these rows in the opposite order.
            slots = len(re.findall(r'<td\b[^>]*colspan=[\"\']2[\"\']', row, re.I))
            if slots not in (2, 3):
                raise ValueError('Unrecognized lineup row positions')
            lines[group]['forwards' if slots == 3 else 'defenders'].extend(players)
            first_row = False
    coaches = {}
    for label, key in [('Head Coach', 'head'), ('Assistant Coach', 'assistant')]:
        match = re.search(label + r':\s*</strong>(.*?)(?:</td>|</tr>)', section, re.S | re.I)
        if match:
            raw = text(match[1])
            parts = raw.split(',', 1)
            coaches[key] = (parts[1].strip() + ' ' + parts[0].strip()) if len(parts) == 2 else raw
    count = len(goalies) + sum(len(v['forwards']) + len(v['defenders']) for v in lines.values())
    if count == 0:
        return None
    if not goalies or not any(v['forwards'] for v in lines.values()):
        raise ValueError('Incomplete or unexpected lineup structure')
    return {'schemaVersion': 2, 'lines': lines, 'goalies': goalies, 'extras': extras, 'coaches': coaches,
            'source': BASE + '/Game/LineUps/'}


def build(force=False):
    now = datetime.now(ZoneInfo('Europe/Stockholm'))
    old = json.loads(OUTPUT.read_text()) if OUTPUT.exists() else {'games': []}
    pending = any(due_checkpoint(g, 'lineup', now, g.get('lineupChecks', {})) for g in old.get('games', []))
    daily = daily_schedule_due(now, old.get('scheduleDailyCheckedAt'))
    if not force and not pending and not daily:
        print('No lineup or daily schedule checkpoint due.')
        return
    if force or daily or not old.get('screenConfig'):
        config = screen_config(download(SCREEN_URL))
        csv_games = parse_csv(download(config['csv']))
    else:
        config = old['screenConfig']
        csv_games = [dict(game) for game in old.get('games', [])]
    # Read the exact same CSV and resolve IDs through the existing screen worker.
    home_games = [g for g in csv_games if g['home'] == TEAM]
    if not home_games or len({g['matchNumber'] for g in csv_games}) != len(csv_games):
        raise ValueError('Missing home matches or duplicate match numbers')
    home_games = merge_schedule(home_games, old.get('games', []), now.date().isoformat())
    cache = {g['matchNumber']: g for g in old.get('games', [])}
    errors = []
    for game in home_games:
        previous = cache.get(game['matchNumber'], {})
        if any(game[key] != previous.get(key) for key in ['date', 'time', 'home', 'away']):
            previous = {}
        # Retain a previously discovered ID for this exact match identity.
        game['gameId'] = game['gameId'] or previous.get('gameId')
        game['lineup'] = previous.get('lineup')
        game['checkedAt'] = previous.get('checkedAt')
        game['status'] = previous.get('status', 'published' if game['lineup'] else 'unpublished')
        if previous.get('resolutionMessage'):
            game['resolutionMessage'] = previous['resolutionMessage']
        game['lineupChecks'] = dict(previous.get('lineupChecks', {}))
        slot = due_checkpoint(game, 'lineup', now, game['lineupChecks'])
        manual_refresh = force and game['date'] <= now.date().isoformat()
        if slot or manual_refresh:
            if slot:
                game['lineupChecks'][slot['key']] = dict(slot, result='attempted')
            try:
                if game['date'] > now.date().isoformat() and not (game['gameId'] or config['knownIds'].get(game['matchNumber'])):
                    check_future_game(game, config)
                    game['checkedAt'] = now.isoformat()
                    continue
                game['gameId'] = resolve_game_id(game, config)
                game.pop('resolutionMessage', None)
                markup = download(BASE + '/Game/LineUps/' + game['gameId'])
                headings = [text(h) for h in re.findall(r'<h[23]\b[^>]*>(.*?)</h[23]>', markup, re.S | re.I)]
                expected = game['home'] + ' - ' + game['away']
                if expected.casefold() not in [h.casefold() for h in headings] or game['date'] + ' ' + game['time'] not in headings:
                    game['gameId'] = None
                    raise MatchUnavailable('Matchidentiteten på LineUps stämmer inte med spelschemat')
                roster = parse_lineup(markup)
                game['checkedAt'] = now.isoformat()
                if roster:
                    roster['source'] += game['gameId']
                    game['lineup'] = roster
                    game['status'] = 'published'
                    if slot:
                        game['lineupChecks'][slot['key']]['result'] = 'published'
                else:
                    # Do not advertise a cached roster as newly confirmed.
                    game['status'] = 'stale' if game['lineup'] else 'unpublished'
            except MatchUnavailable as exc:
                game['status'] = 'stale' if game['lineup'] else 'unresolved'
                game['resolutionMessage'] = str(exc)
                errors.append(game['matchNumber'] + ': ' + str(exc))
            except Exception as exc:
                game['status'] = 'stale' if game['lineup'] else 'error'
                errors.append(game['matchNumber'] + ': ' + str(exc))
    demo = old.get('demo')
    if not demo or force:
        demo_game = next((dict(g) for g in csv_games if g['matchNumber'] == '95752014'), None)
        if not demo_game:
            demo_game = {'date': '2026-10-04', 'time': '13:15', 'home': 'IFK Tumba IK',
                         'away': TEAM, 'venue': 'Ishuset', 'gameId': '1115202', 'matchNumber': '95752014'}
        demo_game['gameId'] = resolve_game_id(demo_game, config)
        demo_game['lineup'] = parse_lineup(download(BASE + '/Game/LineUps/' + demo_game['gameId']))
        if not demo_game['lineup']:
            raise ValueError('Test game has no readable Sollentuna lineup')
        demo_game['lineup']['source'] += demo_game['gameId']
        demo_game.update(status='published', checkedAt=now.isoformat())
        demo = demo_game
    payload = {'team': TEAM, 'competition': 'U18 Herr Allettan Östra Fortsättning', 'season': '2026–2027',
               'scheduleUrl': SCHEDULE, 'csvUrl': config['csv'], 'configurationSource': SCREEN_URL,
               'workerUrl': config['live'], 'scheduleCheckedAt': now.isoformat(),
               'games': home_games, 'demo': demo, 'errors': errors,
               'screenConfig': config,
               'scheduleDailyCheckedAt': now.isoformat() if daily else old.get('scheduleDailyCheckedAt')}
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    temporary = OUTPUT.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(OUTPUT)
    print(f'Updated {len(home_games)} home matches; {len(errors)} retrieval errors.')
    if errors:
        print('\n'.join(errors))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--force', action='store_true')
    build(parser.parse_args().force)
