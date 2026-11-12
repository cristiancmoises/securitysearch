#!/usr/bin/env python3
"""Build, stage and replace the existing container; restore it on cutover failure.
Run as root on the Docker host. Uses the local Docker socket, never a remote API.
"""
import copy
import datetime
import fcntl
import http.client
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import stat
import shutil
import re
import socket
import subprocess
import sys
import time
import tempfile
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
VERSION = '0.9.42'
ASSET_VERSION = 42
APP = '/var/www/html/4get'
BACKUP_ROOT = Path('/root/securitysearch-backups')
LOCK_PATH = '/run/lock/securitysearch-update.lock'

class DockerAPIError(RuntimeError):
    def __init__(self, method, status):
        self.status = status
        super().__init__(f'Docker API {method} failed (HTTP {status}).')

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')

def api(method, path, data=None):
    conn = UnixHTTP('localhost', timeout=90)
    try:
        body = json.dumps(data).encode() if data is not None else None
        conn.request(method, path, body, {'Content-Type': 'application/json'})
        response = conn.getresponse()
        raw = response.read()
        if response.status >= 400:
            # Engine errors may contain environment values or private paths.
            raise DockerAPIError(method, response.status)
        return json.loads(raw) if raw else None
    finally:
        conn.close()

def run(*args, capture=False):
    return subprocess.run(args, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None).stdout

def inspect(name):
    return api('GET', '/containers/'+urllib.parse.quote(name, safe='')+'/json')

def find_container(name):
    try:
        return inspect(name)
    except DockerAPIError as error:
        if error.status == 404:
            return None
        raise

def owned_container(name, image):
    found = find_container(name)
    if found is None:
        return None
    config = found.get('Config', {})
    if config.get('Image') != image or config.get('Labels', {}).get('co.securityops.release') != VERSION:
        raise RuntimeError('A staging name belongs to another container; cleanup stopped.')
    return found['Id']

def create_payload(old, image, candidate=False):
    config = copy.deepcopy(old['Config'])
    config['Image'] = image
    # The new image owns startup and health behavior. Preserve service settings.
    built = api('GET', '/images/'+urllib.parse.quote(image, safe='')+'/json')['Config']
    for key in ('Entrypoint','Cmd','WorkingDir','Healthcheck'):
        if key in built:
            config[key] = built[key]
        else:
            config.pop(key, None)
    config['Labels'] = {k:v for k,v in (config.get('Labels') or {}).items()
                        if not k.startswith('com.docker.compose.')}
    config['Labels']['co.securityops.release'] = VERSION
    host = copy.deepcopy(old['HostConfig'])
    host['AutoRemove'] = False
    host['ContainerIDFile'] = ''
    # Only retained read-only private data mounts are added here.
    host.setdefault('Binds', [])
    if host['Binds'] is None:
        host['Binds'] = []
    # Image-declared anonymous volumes appear only in inspect Mounts. Bind
    # their actual names so Docker does not silently allocate empty replacements.
    explicit = {m.get('Target') for m in host.get('Mounts', [])}
    for bind in host['Binds']:
        parts = bind.split(':')
        if len(parts) >= 2:
            explicit.add(parts[1])
    for mount in old.get('Mounts', []):
        dest = mount['Destination']
        if mount['Type'] == 'volume' and dest not in explicit:
            host['Binds'].append(mount['Name']+':'+dest+('' if mount.get('RW',True) else ':ro'))
    host['Binds'] += old.get('_private_binds', [])
    if candidate:
        host['RestartPolicy'] = {'Name':'no'}
        host['PortBindings'] = {}
        host['PublishAllPorts'] = False
    config['HostConfig'] = host
    endpoints = {}
    for name, network in old['NetworkSettings']['Networks'].items():
        # Let Docker allocate addresses. Never duplicate live container aliases
        # on the candidate or revive a stale dynamic IP from docker inspect.
        endpoint = {}
        if not candidate:
            aliases = network.get('Aliases') or []
            endpoint['Aliases'] = [a for a in aliases if a not in (old['Id'], old['Id'][:12])]
        endpoints[name] = endpoint
    config['NetworkingConfig'] = {'EndpointsConfig': endpoints}
    return config

def validate_source_marker(marker):
    """Check the release-owned asset marker without logging arbitrary PHP output.

    This gate also runs on the replacement. A mismatch stays fatal; it does not
    rewrite configuration, accept an older asset, or imply that a mount is at fault.
    """
    expected = f'{ASSET_VERSION}|Black'
    if isinstance(marker, str) and len(marker) <= 128 and marker.strip() == expected:
        return
    asset, theme = 'unreadable', 'unreadable'
    if isinstance(marker, str) and len(marker) <= 128:
        fields = marker.strip().split('|')
        if len(fields) == 2:
            if re.fullmatch(r'[0-9]{1,6}', fields[0]):
                asset = fields[0]
            theme = 'Black' if fields[1] == 'Black' else 'not Black'
    raise RuntimeError(
        f'Readiness source/config mismatch: expected asset {ASSET_VERSION} / theme Black; '
        f'observed asset {asset} / theme {theme}. '
        'The configuration was not changed by this check; inspect the effective source/configuration.'
    )


def healthy(cid):
    deadline = time.monotonic()+100
    while time.monotonic() < deadline:
        state = inspect(cid)['State']
        if state.get('Status') in ('dead','exited','removing'):
            raise RuntimeError('New container exited before readiness.')
        if state.get('Health',{}).get('Status') == 'healthy':
            # Verify the source/config version and required local assets too.
            marker = run('docker','exec',cid,'php','-r',
                         'require "data/config.php"; echo config::VERSION."|".config::DEFAULT_THEME;',capture=True)
            validate_source_marker(marker)
            try:
                runtime = run('docker','exec',cid,'sh','-c',
                              'test "$(cat /run/securitysearch-php-runtime)" = fpm && '
                              'httpd -M 2>/dev/null | grep -q "mpm_event_module" && '
                              '! httpd -M 2>/dev/null | grep -q "php_module" && '
                              'test -s /run/securitysearch-php-fpm.pid && '
                              'kill -0 "$(cat /run/securitysearch-php-fpm.pid)" && printf fpm',capture=True)
            except Exception as error:
                raise RuntimeError('PHP-FPM/event runtime failed readiness; production is unchanged.') from error
            if runtime.strip() != 'fpm':
                raise RuntimeError('PHP-FPM/event runtime identity failed readiness.')
            html = run('docker','exec',cid,'curl','-fsS','--max-time','10',
                       'http://127.0.0.1/',capture=True)
            if 'In Code We Trust.' not in html or 'zupt-web.securityops.co' not in html or '<script' in html.lower() or any('data-home-style="'+name+'"' not in html for name in ('base','black','controls')) or re.search(r'<link\b[^>]*rel=["\']stylesheet["\']',html,re.I):
                raise RuntimeError('New home page failed its content check.')
            headers = run('docker','exec',cid,'curl','-fsSI','--max-time','10',
                          'http://127.0.0.1/',capture=True).lower()
            if ("script-src 'none'" not in headers or "connect-src 'none'" not in headers or
                    'x-securitysearch-render: static-home' not in headers or
                    'cache-control: public, max-age=60' not in headers or
                    'vary:' not in headers or 'cookie' not in headers or 'authorization' not in headers):
                raise RuntimeError('New anonymous home fast path or script-free policy failed readiness.')
            image_headers = run('docker','exec',cid,'curl','-fsSI','--max-time','10',
                                'http://127.0.0.1/images',capture=True).lower()
            if "script-src 'self'" not in image_headers or "connect-src 'self'" not in image_headers or 'refresh:' in image_headers:
                raise RuntimeError('Image pagination policy failed readiness.')
            script = run('docker','exec',cid,'curl','-fsS','--max-time','10',
                         f'http://127.0.0.1/static/images-infinite.js?v{ASSET_VERSION}',capture=True)
            if 'IntersectionObserver' not in script or 'createDocumentFragment' not in script:
                raise RuntimeError('Image pagination asset is missing or masked.')
            motion = run('docker','exec',cid,'curl','-fsS','--max-time','10',
                         f'http://127.0.0.1/static/images-motion.js?v{ASSET_VERSION}',capture=True)
            if 'MutationObserver' not in motion or 'MAX_PLAYING' not in motion:
                raise RuntimeError('Animated preview asset is missing or masked.')
            adapters = run('docker','exec',cid,'php','-r',
                           'require "data/config.php"; require "lib/frontend.php"; require "lib/search_execution.php"; require "lib/image_poster.php"; require "scraper/reddit.php"; require "scraper/binternet.php"; require "scraper/newswire.php"; echo class_exists("newswire") && class_exists("news_sources") && class_exists("reddit") && class_exists("provider_http") && class_exists("binternet") && function_exists("securitysearch_theme_picker") && function_exists("image_poster_body") ? "ready" : "missing";',capture=True)
            if adapters.strip() != 'ready':
                raise RuntimeError('New provider/media helpers are missing or masked.')
            return
        time.sleep(2)
    raise RuntimeError('New container did not become healthy within 100 seconds.')

def audit_failure_excerpt(output):
    """Show bounded failing-command sections; never discard the complete log.

    The shell runner prints FAILED markers even if a child exits without a
    traceback. Passing test output must not obscure an earlier failing suite.
    Only offline audit output is accepted here; live provider logs are separate.
    """
    output = output or ''
    headers = list(re.finditer(r'^=== OFFLINE TEST: .+ ===$', output, re.M))
    summary = output.rfind('=== OFFLINE AUDIT SUMMARY ===')
    failed = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(output)
        if summary >= header.end():
            end = min(end, summary)
        section = output[header.start():end].strip()
        if re.search(r'^FAILED \(exit [1-9][0-9]*\): ', section, re.M):
            lines = section.splitlines()
            if len(lines) > 72:
                section = '\n'.join(lines[:12] + ['[... middle of test output omitted ...]'] + lines[-60:])
            if len(section) > 3400:
                section = section[:350] + '\n[... output truncated ...]\n' + section[-2900:]
            failed.append(section)
    if not failed:
        return '\n'.join(output.splitlines()[-120:])[-24000:] or '[The audit container produced no output.]'
    pieces = failed[:6]
    if len(failed) > 6:
        pieces.append(str(len(failed) - 6) + ' additional failures; read the complete offline-audit.log.')
    if summary >= 0:
        pieces.append(output[summary:][-1800:])
    return '\n\n'.join(pieces)[:24000]


def audit_capture(argv, backup):
    return deployment_module('audit_stream').capture(argv, backup)


def offline_audit(image, backup):
    """Require bounded, complete native evidence before any candidate/provider/cutover.

    The audit container has no production environment, mounts, or network. Its
    output is streamed to an exclusive private log. Timeout/overflow/incomplete
    transcripts fail closed even if an exit status happens to be zero.
    """
    evidence = deployment_module('audit_evidence')
    commands = evidence.source_commands(ROOT)
    records = deployment_module('deployment_state')
    expected_identity = records.identity(backup)
    audit_image = image + '-audit'
    with tempfile.TemporaryDirectory(prefix='securitysearch-audit-build-') as temp:
        context = Path(temp)
        (context/'Dockerfile').write_text('FROM '+image+'\nRUN apk add --no-cache python3 nodejs git fish\n')
        run('docker','build','-t',audit_image,str(context))
    cid = run('docker','create','--network','none','--log-driver','none','--entrypoint','/bin/sh',
              '--workdir',APP,audit_image,'-c','exec 2>&1; sh scripts/test.sh --keep-going',capture=True).strip()
    if not re.fullmatch(r'[a-f0-9]{64}',cid):
        raise RuntimeError('The isolated audit container could not be created.')
    try:
        run('docker','cp',str(ROOT)+'/.',cid+':'+APP)
        capture, raw = audit_capture(['docker','start','--attach',cid], backup)
        state = inspect(cid).get('State') or {}
        code = state.get('ExitCode')
        reason = 'complete'
        proof = None
        if (capture.get('reason') != 'completed' or type(capture.get('returncode')) is not int
                or capture['returncode'] != 0 or type(code) is not int or code != 0
                or state.get('Running') is not False or state.get('Status') != 'exited'):
            reason = 'execution_not_successful'
        else:
            try:
                proof = evidence.validate_log(raw, commands)
            except evidence.EvidenceError as error:
                reason = str(error)
        report = {'schema': 1, 'version': VERSION, 'status': 'ok' if proof else 'failed',
                  'reason': reason, 'container': cid, 'audit_image': audit_image,
                  'capture': capture, 'container_exit': code, 'proof': proof}
        records.write_record(backup, 'offline-audit-result.json', report, expected_identity)
        if proof is None:
            print('\n--- Offline audit failed: '+reason+'; complete or bounded partial log retained ---',
                  file=sys.stderr, flush=True)
            print(audit_failure_excerpt(raw.decode('utf-8', errors='replace')), file=sys.stderr, flush=True)
            raise RuntimeError('Offline audit failed; production is unchanged. Inspect '+str(backup/'offline-audit.log'))
        print('All '+str(len(commands))+' offline release commands verified in order with zero failures.', flush=True)
    finally:
        # Kill only the exact disposable audit container, also after timeout or interruption.
        run('docker','rm','--force',cid)


def live_binternet_gate(cid, backup):
    """Bounded real request from this candidate's actual network and config."""
    run('docker','cp',str(ROOT/'scripts/provider-probe.php'),cid+':/tmp/securitysearch-provider-probe.php')
    result = run('docker','exec','--workdir',APP,cid,'timeout','35','php','-d','apc.enable_cli=1',
                 '/tmp/securitysearch-provider-probe.php','binternet','images','teste','2',capture=True)
    (backup/'binternet-live.json').write_text(result)
    report = json.loads(result)
    if report.get('status') != 'ok' or report.get('first_count',0) < 1:
        raise RuntimeError('Live Binternet gate failed; production is unchanged. Inspect '+str(backup/'binternet-live.json'))
    print('Binternet returned real results from the VPS candidate; available pagination checked.',flush=True)


def live_skunkyart_gate(cid, backup):
    """Use the candidate adapter, at most two real service pages, no fallback."""
    run('docker','cp',str(ROOT/'scripts/provider-probe.php'),cid+':/tmp/securitysearch-provider-probe.php')
    raw = run('docker','exec','--workdir',APP,cid,'timeout','35','php','-d','apc.enable_cli=1',
              '/tmp/securitysearch-provider-probe.php','skunkyart','images','landscape','2',capture=True)
    if not isinstance(raw,str) or len(raw)>16384:
        raise RuntimeError('SkunkyArt probe exceeded its evidence limit.')
    report=json.loads(raw)
    valid=(isinstance(report,dict) and report.get('provider')=='skunkyart' and report.get('page')=='images'
           and report.get('status')=='ok' and type(report.get('first_count')) is int
           and 1<=report['first_count']<=100 and isinstance(report.get('pages'),list)
           and 1<=len(report['pages'])<=2)
    clean={'schema':1,'version':VERSION,'provider':'skunkyart','status':'unavailable','pages':[]}
    if valid:
        for number,row in enumerate(report['pages'],1):
            if (not isinstance(row,dict) or row.get('number')!=number or type(row.get('count')) is not int
                    or not 0<=row['count']<=100 or type(row.get('has_next')) is not bool):
                valid=False;break
            clean['pages'].append({k:row[k] for k in ('number','count','has_next')})
        if clean['pages'] and clean['pages'][0]['count']!=report['first_count']:valid=False
        if clean['pages'] and clean['pages'][0]['has_next'] and len(clean['pages'])!=2:valid=False
        if valid:
            clean['status']='ok';clean['first_count']=report['first_count']
    deployment_module('deployment_state').write_record(backup,'skunkyart-live.json',clean,google_backup_identity(backup))
    if not valid:raise RuntimeError('SkunkyArt candidate search/pagination failed; production is unchanged.')
    print('SkunkyArt returned real DeviantArt results from the VPS candidate; available pagination checked.',flush=True)


# These match service_pool::allowed(). A failed live check never stops production.
REDLIB_ORIGINS = ('https://redlib.privacyredirect.com', 'https://redlib.nadeko.net',
                  'https://redlib.privadency.com')

def set_redlib_primary(old, origin):
    if origin not in REDLIB_ORIGINS:
        raise RuntimeError('Refused an unapproved Redlib destination.')
    env = dict(x.split('=', 1) for x in old['Config'].get('Env', []) if '=' in x)
    env['FOURGET_REDLIB_PRIMARY'] = origin
    old['Config']['Env'] = [k+'='+v for k,v in env.items()]

def live_redlib_gate(cid, backup):
    """Select only an origin returning nonempty parsed feed AND keyword results."""
    run('docker','cp',str(ROOT/'scripts/redlib-probe.php'),cid+':/tmp/securitysearch-redlib-probe.php')
    try:
        raw = run('docker','exec','--workdir',APP,cid,'timeout','40','php','-d','apc.enable_cli=1',
                  '/tmp/securitysearch-redlib-probe.php',capture=True)
        report = json.loads(raw)
    except Exception:
        report = {'status':'unavailable','reason':'probe_execution_failed'}
    (backup/'redlib-live.json').write_text(json.dumps(report, indent=2))
    origin = report.get('origin') if isinstance(report,dict) else None
    rows = report.get('attempts',[]) if isinstance(report,dict) else []
    row = rows[-1] if isinstance(rows,list) and rows and isinstance(rows[-1],dict) else {}
    if (not isinstance(report,dict) or report.get('status') != 'ok' or origin not in REDLIB_ORIGINS
        or row.get('origin') != origin or row.get('status') != 'ok'
        or any(type(row.get(k)) is not int or not 1 <= row[k] <= 25 for k in ('feed_count','search_count'))):
        raise RuntimeError('No approved Redlib instance passed both feed and keyword search; production is unchanged. Inspect '+str(backup/'redlib-live.json'))
    print('Verified Redlib feed and keyword search from candidate: '+origin,flush=True)
    return origin

def verify_redlib_config(cid, origin):
    effective = run('docker','exec','--workdir',APP,cid,'php','-r',
                    'require "data/config.php"; require "lib/service_pool.php"; echo service_pool::primary();',capture=True).strip()
    if effective != origin:
        raise RuntimeError('The replacement did not retain the verified Redlib primary.')


# The default news product is RSS, not Reddit. Redlib remains an optional scraper.
NEWS_SOURCES = ('google', 'bing')
NEWS_MARKETS = ('en-US', 'pt-BR')

def set_news_primary(old, source, market):
    if source not in NEWS_SOURCES or market not in NEWS_MARKETS:
        raise RuntimeError('Refused an unapproved news source or edition.')
    env = dict(x.split('=',1) for x in old['Config'].get('Env',[]) if '=' in x)
    env.update(FOURGET_DEFAULT_SCRAPER_NEWS='newswire', FOURGET_NEWS_RSS_PRIMARY=source,
               FOURGET_NEWS_RSS_MARKET=market)
    old['Config']['Env'] = [k+'='+v for k,v in env.items()]

def live_news_gate(cid, backup):
    """Require a real headline feed AND keyword results; no Redlib gate bypass."""
    run('docker','cp',str(ROOT/'scripts/news-rss-probe.php'),cid+':/tmp/securitysearch-news-rss-probe.php')
    try:
        raw = run('docker','exec','--workdir',APP,cid,'timeout','30','php','-d','apc.enable_cli=1',
                  '/tmp/securitysearch-news-rss-probe.php',capture=True)
        report = json.loads(raw)
    except Exception:
        report = {'status':'unavailable','reason':'probe_execution_failed'}
    # The probe emits only identifiers, counts, statuses and timings, never article/query bodies.
    (backup/'news-live.json').write_text(json.dumps(report, indent=2))
    source = report.get('source') if isinstance(report,dict) else None
    market = report.get('market') if isinstance(report,dict) else None
    rows = report.get('attempts',[]) if isinstance(report,dict) else []
    row = rows[-1] if isinstance(rows,list) and rows and isinstance(rows[-1],dict) else {}
    stages = row.get('stages',{})
    valid = (isinstance(report,dict) and report.get('status')=='ok' and report.get('provider')=='newswire'
             and source in NEWS_SOURCES and market in NEWS_MARKETS and row.get('source')==source
             and row.get('status')=='ok' and isinstance(stages,dict)
             and all(type(row.get(k)) is int and 1<=row[k]<=40 for k in ('feed_count','search_count')))
    if valid:
        valid = all(isinstance(stages.get(k),dict) and stages[k].get('status')=='ok'
                    and type(stages[k].get('count')) is int and stages[k]['count']==row[k+'_count']
                    for k in ('feed','search'))
    if not valid:
        # Print the bounded safe per-stage evidence immediately; preserve the complete report.
        for attempt in rows[:2] if isinstance(rows,list) else []:
            if not isinstance(attempt,dict) or attempt.get('source') not in NEWS_SOURCES: continue
            evidence=attempt.get('stages',{})
            if not isinstance(evidence,dict): continue
            for kind in ('feed','search'):
                stage=evidence.get(kind,{})
                if not isinstance(stage,dict): continue
                safe={k:v for k,v in stage.items() if k in ('status','count','reason','http_status','curl_errno','milliseconds')
                      and isinstance(v,(str,int,float,type(None))) and len(str(v))<=100}
                print('News probe '+attempt['source']+' '+kind+': '+json.dumps(safe),flush=True)
        raise RuntimeError('No RSS source passed both headlines and keyword search; production is unchanged. Inspect '+str(backup/'news-live.json'))
    print('Verified RSS headlines and keyword search from candidate: '+source+' / '+market,flush=True)
    return source, market

def verify_news_config(cid, source, market):
    effective = run('docker','exec','--workdir',APP,cid,'php','-r',
                    'require "data/config.php"; require "lib/news_sources.php"; echo config::DEFAULT_SCRAPER_NEWS."|".news_sources::primary()."|".news_sources::market();',capture=True).strip()
    if effective != 'newswire|'+source+'|'+market:
        raise RuntimeError('The replacement did not retain the verified RSS news configuration.')



def google_backup_identity(backup):
    """Reject a missing/replaced report directory; never recreate lost state."""
    try:
        info = backup.lstat()
    except OSError as error:
        raise RuntimeError(
            'Google evidence directory unavailable; stage=check-directory errno=' +
            str(error.errno) + '. No directory was recreated; cutover is forbidden.'
        ) from error
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError('Google evidence directory is not a real directory; cutover is forbidden.')
    return info.st_dev, info.st_ino


def assert_google_backup(backup, identity):
    if google_backup_identity(backup) != identity:
        raise RuntimeError('Google evidence directory identity changed; cutover is forbidden.')


def write_google_evidence(backup, report, identity):
    """Atomically replace only this run's sanitized JSON, without following links."""
    assert_google_backup(backup, identity)
    data = (json.dumps(report, indent=2) + '\n').encode('utf-8')
    if len(data) > 65536:
        raise RuntimeError('Google evidence exceeded its byte limit; cutover is forbidden.')
    directory_fd = None
    temporary_name = None
    try:
        directory_fd = os.open(str(backup), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(directory_fd)
        if (info.st_dev, info.st_ino) != identity:
            raise RuntimeError('Google evidence directory identity changed before write.')
        try:
            target = os.stat('google-live.json', dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            target = None
        if target is not None and not stat.S_ISREG(target.st_mode):
            raise RuntimeError('Google evidence target is not a regular file; cutover is forbidden.')
        temporary_name = '.google-live-' + os.urandom(16).hex() + '.tmp'
        fd = os.open(temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory_fd)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        assert_google_backup(backup, identity)
        os.replace(temporary_name, 'google-live.json',
                   src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        temporary_name = None
        os.fsync(directory_fd)
        assert_google_backup(backup, identity)
    except OSError as error:
        raise RuntimeError(
            'Cannot persist Google evidence; stage=write-report file=google-live.json errno=' +
            str(error.errno) + '. Original provider results are not certified; cutover is forbidden.'
        ) from error
    finally:
        if directory_fd is not None:
            if temporary_name is not None:
                try:
                    os.unlink(temporary_name, dir_fd=directory_fd)
                except OSError:
                    pass
            os.close(directory_fd)


def safe_deployment_error(error):
    """Keep errno and source location, never dump subprocess output or secrets."""
    if isinstance(error, RuntimeError):
        return str(error)
    text = type(error).__name__
    if isinstance(error, OSError):
        text += ' errno=' + str(error.errno)
        # Filenames/executable arguments can contain credentials. Use known names only.
        filename = getattr(error, 'filename', None)
        if filename in ('docker', 'curl', 'flock'):
            text += ' executable=' + filename
        else:
            text += ' resource=unclassified'
    tb = error.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == __file__:
            location = str(tb.tb_lineno)
        tb = tb.tb_next
    if 'location' in locals():
        text += ' source=scripts/deploy-ionos.py:' + location
    return text


def safe_google_trace(value):
    """Allowlisted transport metadata only; never URLs, queries, bodies or headers."""
    if not isinstance(value, list) or not 1 <= len(value) <= 12:
        return None
    result = []
    for row in value:
        if not isinstance(row, dict) or row.get('provider') != 'google' or row.get('stage') not in ('transport', 'cooldown'):
            return None
        safe = {'stage': row['stage']}
        for key, bound in (('http_status', 599), ('curl_errno', 999), ('body_bytes', 8 * 1024 * 1024)):
            number = row.get(key)
            if type(number) is not int or not 0 <= number <= bound:
                return None
            safe[key] = number
        number = row.get('milliseconds')
        if type(number) not in (int, float) or not math.isfinite(number) or not 0 <= number <= 3600000:
            return None
        safe['milliseconds'] = round(number, 3)
        result.append(safe)
    return result


def live_google_gate(cid, backup):
    """Explicit operator opt-in: require actual Google web AND image records.

    No fallback, production mutation, visitor query or raw provider body is used.
    Refusal/challenge failures are never retried. HTTP 429 is retried only after
    bounded backoff so a temporary provider throttle cannot force an immediate
    cutover failure while still requiring genuine Google results before cutover.
    """
    backup_identity = google_backup_identity(backup)
    report = {'schema': 1, 'version': VERSION, 'provider': 'google', 'attempts': []}
    max_attempts = 3

    def probe(page, attempt):
        row = {'page': page, 'attempt': attempt, 'status': 'unavailable', 'reason': 'probe_execution_failed'}
        try:
            raw = run('docker', 'exec', '--user', 'apache', '--workdir', APP, cid,
                      'timeout', '-s', 'TERM', '18', 'php', '-d', 'apc.enable_cli=1',
                      'lib/search_probe.php', 'google', page, capture=True)
            code = 0
        except subprocess.CalledProcessError as error:
            raw, code = error.stdout or '', error.returncode
        except OSError as error:
            row['os_error'] = type(error).__name__
            if type(error.errno) is int and 0 <= error.errno <= 4095:
                row['errno'] = error.errno
            raw, code = '', -1
        except Exception:
            raw, code = '', -1
        try:
            if not isinstance(raw, str) or len(raw) > 32768:
                raise ValueError('invalid report size')
            data = json.loads(raw)
            if (not isinstance(data, dict) or type(data.get('schema')) is not int or data.get('schema') != 1 or
                    data.get('version') != VERSION or data.get('provider') != 'google' or
                    data.get('page') != page):
                raise ValueError('invalid report identity')
            count = data.get('result_count')
            if code == 0 and data.get('status') == 'ok' and type(count) is int and 1 <= count <= 100:
                return {'page': page, 'attempt': attempt, 'status': 'ok', 'count': count}
            trace = safe_google_trace(data.get('trace'))
            if trace is not None:
                row['trace'] = trace
            row['reason'] = 'no_verified_results'
            failure = data.get('failure', {})
            if isinstance(failure, dict):
                reason = failure.get('reason')
                if reason in ('rate_limited', 'refused', 'challenge', 'transport', 'gateway',
                              'redirect', 'body_limit', 'format', 'bootstrap_format', 'busy', 'deadline'):
                    row['reason'] = reason
                for key, bound in (('http_status', 599), ('curl_errno', 999), ('retry_after', 3600)):
                    value = failure.get(key)
                    if type(value) is int and 0 <= value <= bound:
                        row[key] = value
        except (ValueError, TypeError, KeyError):
            pass
        return row

    for page in ('web', 'images'):
        row = None
        for attempt in range(1, max_attempts + 1):
            assert_google_backup(backup, backup_identity)
            row = probe(page, attempt)
            report['attempts'].append(row)
            if row['status'] == 'ok':
                break
            if row.get('reason') != 'rate_limited' or attempt >= max_attempts:
                break
            retry_after = row.get('retry_after', 0)
            if retry_after > 300:
                row['retry_deferred_seconds'] = retry_after
                print('Google requested a retry beyond this deployment wait budget; no early retry.', flush=True)
                break
            delay = max(60, retry_after) if retry_after else (60 if attempt == 1 else 120)
            row['backoff_seconds'] = delay
            write_google_evidence(backup, report, backup_identity)
            print('Google candidate probe rate-limited for '+page+'; waiting '+str(delay)+' seconds before bounded retry '+str(attempt + 1)+'/'+str(max_attempts)+'.', flush=True)
            time.sleep(delay)
        if row is None or row['status'] != 'ok':
            if page == 'web':
                report['attempts'].append({'page': 'images', 'status': 'not_tested', 'reason': 'preceding_failure'})
            report['status'] = 'unavailable'
            write_google_evidence(backup, report, backup_identity)
            print('Google candidate probe: ' + json.dumps(row), flush=True)
            raise RuntimeError('Requested Google verification failed before cutover; production is unchanged. Inspect ' + str(backup / 'google-live.json'))
    report['status'] = 'ok'
    write_google_evidence(backup, report, backup_identity)
    print('Verified actual Google web and image results from this candidate. This is not a latency benchmark.', flush=True)


def validate_operator_pack(directory):
    """Load only the sibling validator, even when this script is imported by path.

    Do not modify sys.path or import a same-named module from the caller's CWD,
    PYTHONPATH or sys.modules. A missing/unsafe helper fails before Docker work.
    """
    helper = Path(__file__).resolve().with_name('operator_themes.py')
    if helper.is_symlink() or not helper.is_file():
        raise RuntimeError('Required deployment helper is missing or unsafe: scripts/operator_themes.py')
    spec = importlib.util.spec_from_file_location('_securitysearch_deploy_operator_themes', helper)
    if spec is None or spec.loader is None:
        raise RuntimeError('Cannot load the bundled operator-theme validator.')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    validator = getattr(module, 'validate', None)
    if not callable(validator):
        raise RuntimeError('Bundled operator-theme validator has no validate function.')
    return validator(directory)


def deployment_module(name):
    # Load by path so source archives and importlib-based tests behave identically.
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts'/(name+'.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def persist_release(backup, receipt, expected_identity):
    deployment_module('deployment_state').write_record(backup, 'release.json', receipt, expected_identity)


def cleanup_before_build(backup, lock_fd, expected_identity, expected_container_id):
    if os.environ.get('SECURITYSEARCH_CLEAN_OLDER') != '1':
        return
    if os.environ.get('SECURITYSEARCH_CONTAINER', 'security-search') != 'security-search':
        raise RuntimeError('Targeted cleanup requires the explicit security-search container.')
    records = deployment_module('deployment_state')
    cleanup = deployment_module('predeploy_cleanup')
    local = cleanup.inspect(cleanup.docker, 'container', 'security-search')
    if local.get('Id') != expected_container_id:
        raise RuntimeError('Docker context differs from the local production container; no cleanup allowed.')
    def record(value):
        records.write_record(backup, 'predeploy-cleanup.json', value, expected_identity)
    print('Pre-build cleanup: stopped old SecuritySearch only; current service, newest rollback and shared data protected.', flush=True)
    result = cleanup.run_cleanup(VERSION, execute=True, lock_fd=lock_fd, record=record)
    print('Old Docker objects removed: '+str(len(result['removed_containers']))+' containers, '+str(len(result['removed_images']))+' images.', flush=True)
    docker_root = run('docker', 'info', '--format', '{{.DockerRootDir}}', capture=True).strip()
    if not docker_root.startswith('/') or '\n' in docker_root or len(docker_root) > 4096:
        raise RuntimeError('Cannot verify Docker storage capacity.')
    for storage in (str(ROOT), docker_root):
        usage = shutil.disk_usage(storage)
        fs = os.statvfs(storage)
        if usage.free < 2*1024*1024*1024 or fs.f_favail < 10000:
            raise RuntimeError('Insufficient build space after targeted cleanup: at least 2 GiB and 10000 inodes required on source and Docker storage. No global prune attempted.')


def audit_only(name, old):
    """Build/audit with in-memory Docker metadata checks, no PHP config export or cutover."""
    guard = deployment_module('production_guard')
    snapshot = guard.snapshot(old)
    observed = run('docker','inspect','--type','container','--format','{{.Id}}',name,capture=True).strip()
    if observed != old['Id']:
        raise RuntimeError('Docker context differs from local production; audit-only stopped.')
    docker_root = run('docker','info','--format','{{.DockerRootDir}}',capture=True).strip()
    if not docker_root.startswith('/') or '\n' in docker_root or len(docker_root) > 4096:
        raise RuntimeError('Cannot verify Docker build storage.')
    for storage in (str(ROOT), docker_root):
        if shutil.disk_usage(storage).free < 2*1024**3 or os.statvfs(storage).f_favail < 10000:
            raise RuntimeError('Audit-only requires 2 GiB and 10000 free inodes. No cleanup was attempted.')
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    suffix = os.urandom(6).hex()
    backup = BACKUP_ROOT/('audit-only-'+stamp+'-'+suffix)
    backup.mkdir(parents=True, mode=0o700)
    records = deployment_module('deployment_state')
    identity = records.identity(backup)
    image = 'security-search-audit-only:v'+VERSION+'-'+stamp.lower()+'-'+suffix
    report = {'schema': 1, 'version': VERSION, 'mode': 'audit-only', 'status': 'started',
              'image': image, 'production_container': old['Id'], 'deployed': False,
              'published': False, 'live_probes': 'not_run', 'old_object_cleanup': False}
    records.write_record(backup, 'audit-only.json', report, identity)
    (backup/'source-directory.txt').write_text(str(ROOT)+'\n')
    try:
        guard.verify(snapshot, inspect(name))
        print('AUDIT ONLY: build and isolated native tests; no old-object cleanup or production replacement.', flush=True)
        run('docker','build','--pull','-t',image,str(ROOT))
        offline_audit(image, backup)
        guard.verify(snapshot, inspect(name))
        report['status'] = 'ok'
        records.write_record(backup, 'audit-only.json', report, identity)
    except (Exception, KeyboardInterrupt):
        report['status'] = 'failed'
        records.write_record(backup, 'audit-only.json', report, identity)
        raise
    print('AUDIT ONLY COMPLETE — NOT DEPLOYED. Evidence: '+str(backup), flush=True)
    return backup


def check_build_capacity():
    docker_root=run('docker','info','--format','{{.DockerRootDir}}',capture=True).strip()
    if not docker_root.startswith('/') or '\n' in docker_root or len(docker_root)>4096:
        raise RuntimeError('Cannot verify Docker build storage.')
    for storage in (str(ROOT),docker_root):
        if shutil.disk_usage(storage).free<2*1024**3 or os.statvfs(storage).f_favail<10000:
            raise RuntimeError('Build requires 2 GiB and 10000 free inodes; no pre-build deletion attempted.')


def main():
    if os.geteuid() != 0:
        raise RuntimeError('Run this updater as root on the IONOS Docker host.')
    operator_pack = ROOT/'static/operator-themes'
    if operator_pack.is_symlink() or operator_pack.exists():
        validate_operator_pack(operator_pack)
    for program in ('docker','curl','flock'):
        if shutil.which(program) is None:
            raise RuntimeError('Required host program is missing: '+program)
    os.umask(0o077)
    lock = open(LOCK_PATH,'w')
    try:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BaseException:
        lock.close()
        raise
    name = os.environ.get('SECURITYSEARCH_CONTAINER','security-search')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*',name):
        raise RuntimeError('Invalid existing container name.')
    old = inspect(name)
    if not old['State'].get('Running'):
        raise RuntimeError('The existing container must be running before this update.')
    if os.environ.get('SECURITYSEARCH_AUDIT_ONLY') == '1':
        try:
            return audit_only(name, old)
        finally:
            lock.close()
    host = old['HostConfig']
    if host.get('AutoRemove') or host.get('Privileged') or host.get('NetworkMode') in ('host','none') or host.get('NetworkMode','').startswith('container:'):
        raise RuntimeError('This updater requires a normal retained container on Docker bridge networks.')
    for network in old['NetworkSettings']['Networks'].values():
        if network.get('IPAMConfig'):
            raise RuntimeError('Explicit static container IP detected; prepare a network-specific cutover before using this updater.')
    ports = host.get('PortBindings') or {}
    if ports.get('80/tcp') != [{'HostIp':'172.17.0.1','HostPort':'5140'}]:
        raise RuntimeError('Expected the reported 172.17.0.1:5140 -> 80 binding. Existing container was not changed.')
    for mount in old.get('Mounts',[]):
        dest = mount['Destination'].rstrip('/')
        allowed = [APP+'/data/api_keys', APP+'/data/proxies', APP+'/data/captcha', APP+'/icons', APP+'/banner']
        masks_app = dest in ('/', '/var', '/var/www', '/var/www/html', APP) or dest.startswith(APP+'/')
        safe_data = any(dest == base or dest.startswith(base+'/') for base in allowed)
        masks_runtime = dest in ('', '/', '/etc', '/usr', '/usr/local') or any(dest == base or dest.startswith(base+'/') for base in ('/etc/apache2','/etc/php84','/etc/php85','/etc/ImageMagick-7','/usr/lib','/bin','/usr/local/etc','/usr/local/bin','/usr/bin','/sbin'))
        if masks_runtime or (masks_app and not safe_data):
            raise RuntimeError('An existing source/configuration mount would mask the update. Existing container was not changed.')
    production_guard = deployment_module('production_guard')
    production_snapshot = production_guard.snapshot(old)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = BACKUP_ROOT/stamp
    backup.mkdir(parents=True, mode=0o700)
    backup_identity = google_backup_identity(backup)
    source_identity = (ROOT.stat().st_dev, ROOT.stat().st_ino)
    (backup/'container.json').write_text(json.dumps(old,indent=2))
    (backup/'source-directory.txt').write_text(str(ROOT)+'\n')
    image = 'security-search:v'+VERSION+'-'+stamp.lower()
    restart_policy = copy.deepcopy(host.get('RestartPolicy') or {'Name':'no'})
    restart_option = restart_policy.get('Name') or 'no'
    if restart_option == 'on-failure' and restart_policy.get('MaximumRetryCount',0):
        restart_option += ':'+str(restart_policy['MaximumRetryCount'])
    rollback_name = name+'-rollback-'+stamp.lower()
    candidate_name = name+'-candidate-'+stamp.lower()
    # Preserve the effective PHP configuration even when operators edited it
    # inside the old container. Never display this credential-bearing output.
    raw = run('docker','exec',old['Id'],'php','-r',
              'require "data/config.php"; echo json_encode((new ReflectionClass("config"))->getConstants(), JSON_THROW_ON_ERROR);',capture=True)
    effective = json.loads(raw)
    env = dict(item.split('=',1) for item in old['Config'].get('Env',[]) if '=' in item)
    for key,value in effective.items():
        if key in ('VERSION','CAPTCHA_DATASET'):
            continue
        if value is None:
            continue
        if isinstance(value, list):
            if any(not isinstance(x,str) for x in value):
                raise RuntimeError('Unsupported nested configuration value; existing container was not changed.')
            value = ','.join(value)
        elif isinstance(value,bool):
            value = 'true' if value else 'false'
        else:
            value = str(value)
        env['FOURGET_'+key] = value
    # This release explicitly migrates the instance default requested by the owner.
    # Browser theme cookies remain user choices; all other effective settings persist.
    env['FOURGET_DEFAULT_THEME'] = 'Black'
    env.pop('FOURGET_VERSION',None)
    # v0.9.30 moves PHP to FPM/event MPM. PHP child concurrency remains capped
    # at the previous 16-worker ceiling; rollback uses the untouched old container.
    env['SECURITYSEARCH_PHP_RUNTIME'] = 'fpm'
    old['Config']['Env'] = [k+'='+v for k,v in env.items()]
    # Migrate away from the failed self-hosted default before candidate startup.
    set_redlib_primary(old, env.get('FOURGET_REDLIB_PRIMARY') if env.get('FOURGET_REDLIB_PRIMARY') in REDLIB_ORIGINS else REDLIB_ORIGINS[0])
    set_news_primary(old, env.get('FOURGET_NEWS_RSS_PRIMARY') if env.get('FOURGET_NEWS_RSS_PRIMARY') in NEWS_SOURCES else NEWS_SOURCES[0], env.get('FOURGET_NEWS_RSS_MARKET') if env.get('FOURGET_NEWS_RSS_MARKET') in NEWS_MARKETS else NEWS_MARKETS[0])
    (backup/'effective-config.json').write_text(raw)
    old['_private_binds'] = []
    for directory in ('api_keys','proxies','captcha'):
        destination = APP+'/data/'+directory
        # Retain existing mounts. Otherwise snapshot private container data and
        # bind that snapshot read-only in both the candidate and replacement.
        if any(m['Destination'].rstrip('/')==destination for m in old.get('Mounts',[])):
            continue
        exists = subprocess.run(['docker','exec',old['Id'],'test','-d',destination],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if exists.returncode == 0:
            target = backup/'data'/directory
            target.parent.mkdir(exist_ok=True)
            run('docker','cp','-a',old['Id']+':'+destination,str(target))
            old['_private_binds'].append(str(target)+':'+destination+':ro')
    production_guard.verify(production_snapshot, inspect(name))
    # Older builds remain available until successful promotion and independent verification.
    # The external operator performs scoped post-success retention, never pre-build cleanup.
    check_build_capacity()
    print('Building the new image while the current service stays online.',flush=True)
    run('docker','build','--pull','-t',image,str(ROOT))
    offline_audit(image,backup)
    candidate = None
    replacement = None
    stopped = False
    renamed = False
    committed = False
    try:
        candidate = api('POST','/containers/create?name='+candidate_name,create_payload(old,image,True))['Id']
        api('POST','/containers/'+candidate+'/start')
        healthy(candidate)
        selected_news, selected_market = live_news_gate(candidate,backup)
        set_news_primary(old, selected_news, selected_market)
        live_binternet_gate(candidate,backup)
        live_skunkyart_gate(candidate,backup)
        if os.environ.get('SECURITYSEARCH_VERIFY_GOOGLE') == '1':
            live_google_gate(candidate,backup)
        api('DELETE','/containers/'+candidate+'?force=1')
        candidate = None
        assert_google_backup(backup, backup_identity)
        if (ROOT.stat().st_dev, ROOT.stat().st_ino) != source_identity:
            raise RuntimeError('Source directory changed; cutover is forbidden.')
        # Store the recovery command before stopping production.
        rollback = backup/'rollback.sh'
        import shlex
        q=shlex.quote
        rollback.write_text('#!/bin/sh\nset -eu\n'+
            'exec 9>'+q(LOCK_PATH)+'\nflock -n 9 || { echo "Another update or rollback is running." >&2; exit 1; }\n'+
            'old_id='+q(old['Id'])+'\nname='+q(name)+'\n'+
            'docker inspect "$old_id" >/dev/null\n'+
            "current_id=$(docker inspect --format '{{.Id}}' \"$name\" 2>/dev/null || true)\n"+
            'if [ "$current_id" = "$old_id" ]; then docker update --restart='+q(restart_option)+' "$old_id" >/dev/null; docker start "$old_id"; exit 0; fi\n'+
            'if [ -n "$current_id" ]; then\n'+
            "  current_image=$(docker inspect --format '{{.Config.Image}}' \"$current_id\")\n"+
            '  [ "$current_image" = '+q(image)+' ] || { echo "The running container belongs to a different update." >&2; exit 1; }\n'+
            '  docker update --restart=no "$current_id" >/dev/null\n'+
            '  docker stop "$current_id"\n'+
            '  docker rename "$current_id" '+q(name+'-failed-'+stamp.lower())+'\nfi\n'+
            'docker rename "$old_id" "$name"\n'+
            'docker update --restart='+q(restart_option)+' "$old_id" >/dev/null\n'+
            'docker start "$old_id"\n')
        rollback.chmod(0o700)
        # The candidate may have spent minutes in provider backoff. Never cut over
        # using an old snapshot after another operator changed the live container.
        production_guard.verify(production_snapshot, inspect(name))
        print('Candidate passed readiness. Replacing the service; this causes a short interruption.',flush=True)
        stopped = True
        # A retained rollback container must not restart after a Docker reboot.
        api('POST','/containers/'+old['Id']+'/update',{'RestartPolicy':{'Name':'no'}})
        api('POST','/containers/'+old['Id']+'/stop?t=30')
        api('POST','/containers/'+old['Id']+'/rename?name='+rollback_name)
        renamed = True
        replacement = api('POST','/containers/create?name='+urllib.parse.quote(name,safe=''),create_payload(old,image))['Id']
        api('POST','/containers/'+replacement+'/start')
        healthy(replacement)
        verify_news_config(replacement, selected_news, selected_market)
        # Verify the preserved host binding, beyond container-internal health.
        run('curl','-fsS','--max-time','10','-o','/dev/null','http://172.17.0.1:5140/')
        # Persistence is part of the transaction: a failed receipt must roll back.
        persist_release(backup, {'image':image,'container':replacement,'rollback_container':rollback_name,'news_source':selected_news,'news_market':selected_market}, backup_identity)
        committed = True
        print('Deployment healthy at 172.17.0.1:5140. NPM upstream remains unchanged.')
        print('Rollback: bash '+str(rollback))
        print('Retain '+str(backup)+'; the running service may mount its private data snapshots.')
    finally:
        recovery_errors = []
        def attempt(method, path, data=None):
            try:
                api(method,path,data)
            except Exception:
                recovery_errors.append(method+' '+path.split('?')[0])
        # Reconcile names when Docker completed a mutation but its response was
        # lost. Only this release's exact image + label may be cleaned up.
        if candidate is None:
            try:
                candidate = owned_container(candidate_name,image)
            except Exception:
                recovery_errors.append('candidate reconciliation')
        if candidate:
            attempt('DELETE','/containers/'+candidate+'?force=1')
        if stopped and not committed:
            print('Cutover failed; restoring the previous container.',file=sys.stderr)
            if replacement is None:
                try:
                    current = find_container(name)
                    if current is not None and current['Id'] != old['Id']:
                        replacement = owned_container(name,image)
                except Exception:
                    recovery_errors.append('replacement reconciliation')
            if replacement:
                attempt('POST','/containers/'+replacement+'/stop?t=10')
                attempt('DELETE','/containers/'+replacement+'?force=1')
            try:
                actual = inspect(old['Id'])
                renamed = actual.get('Name','/'+(rollback_name if renamed else name)) != '/'+name
            except Exception:
                renamed = True
            if renamed:
                attempt('POST','/containers/'+old['Id']+'/rename?name='+urllib.parse.quote(name,safe=''))
            attempt('POST','/containers/'+old['Id']+'/update',{'RestartPolicy':restart_policy})
            attempt('POST','/containers/'+old['Id']+'/start')
            if recovery_errors:
                print('Some recovery operations failed. Run: bash '+str(backup/'rollback.sh'),file=sys.stderr)
            else:
                print('Previous container restarted. Inspect its health before retrying.',file=sys.stderr)
        elif recovery_errors:
            print('Candidate cleanup needs attention: '+str(candidate),file=sys.stderr)

if __name__ == '__main__':
    def interrupted(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,interrupted)
    signal.signal(signal.SIGHUP,interrupted)
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        # Do not print subprocess stderr, inspect data or environment values.
        print('Update stopped: '+safe_deployment_error(error),file=sys.stderr)
        sys.exit(1)
