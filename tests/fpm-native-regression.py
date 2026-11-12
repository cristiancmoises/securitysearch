#!/usr/bin/env python3
"""Native production-image prerequisites for PHP-FPM/event MPM."""
from pathlib import Path
import os, shutil, subprocess, tempfile
ROOT=Path(__file__).resolve().parents[1]

def main():
    binary=shutil.which('php-fpm85')
    if not binary: raise SystemExit('php-fpm85 is required in the production image.')
    runtime=subprocess.run(['php','-n','-r',
        'if (PHP_VERSION_ID < 80512 || !extension_loaded("Zend OPcache") || !function_exists("opcache_get_configuration")) { exit(1); } echo PHP_VERSION;'],
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
    if runtime.returncode:
        raise SystemExit('PHP >= 8.5.12 with built-in Zend OPcache and its configuration function is required.')
    fpm=subprocess.run([binary,'-v'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
    if fpm.returncode or not fpm.stdout.startswith('PHP '+runtime.stdout+' (fpm-fcgi)') or 'with Zend OPcache ' not in fpm.stdout:
        raise SystemExit('PHP-FPM must match the verified CLI version and load Zend OPcache.')
    for path in ('/usr/lib/apache2/mod_mpm_event.so','/usr/lib/apache2/mod_proxy.so','/usr/lib/apache2/mod_proxy_fcgi.so'):
        if not Path(path).is_file(): raise SystemExit('Missing Apache runtime module: '+path)
    with tempfile.TemporaryDirectory() as td:
        cfg=Path(td)/'php-fpm.conf'
        cfg.write_text('[global]\npid = '+td+'/fpm.pid\nerror_log = /proc/self/fd/2\ndaemonize = yes\ninclude='+str(ROOT/'docker/php-fpm/securitysearch.conf')+'\n')
        p=subprocess.run([binary,'-t','-y',str(cfg)],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        if p.returncode: raise SystemExit('PHP-FPM configuration test failed without starting a service.')
    print('PASS: PHP >= 8.5.12, matching FPM, built-in OPcache/configuration, native FPM config and Apache event/proxy_fcgi modules.')
if __name__=='__main__':main()
