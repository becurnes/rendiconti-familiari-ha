"""Optional LAN TLS gateway. It never shares Ingress authentication."""
import ipaddress
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import json
import sys
import threading
NGINX = "/usr/sbin/nginx"

PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def private_network(raw_network):
    if not isinstance(raw_network, str) or "/" not in raw_network:
        raise ValueError("Inserisci la sottorete IPv4 locale in formato CIDR.")
    try:
        network = ipaddress.IPv4Network(raw_network, strict=True)
    except ValueError:
        raise ValueError("Sottorete LAN IPv4 non valida.") from None
    if network.prefixlen < 16 or not any(network.subnet_of(private) for private in PRIVATE_NETWORKS):
        raise ValueError("È necessaria una sottorete LAN IPv4 privata con prefisso da /16 a /32.")
    return network


def read_asset(directory, name, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError(f"File non valido: {name}.")
            data = stream.read(limit + 1)
    except OSError:
        raise ValueError(f"File mancante o illeggibile: {name}.") from None
    if not data or len(data) > limit:
        raise ValueError(f"File non valido: {name}.")
    return data


def prepare_gateway(options, uid, gid, config_path=Path("/config"),
                    runtime=Path("/run/companion-https")):
    # The root-owned parent prevents replacement of the runtime path by the HTTP user.
    try:
        shutil.rmtree(runtime)
    except FileNotFoundError:
        pass
    hostname = options["companion_host"]
    network = private_network(options["companion_rete"])
    try:
        directory = os.open(config_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ValueError("Cartella di configurazione TLS dell’app non disponibile.") from None
    try:
        cert = read_asset(directory, "mobile-fullchain.pem", 128 * 1024)
        key = read_asset(directory, "mobile-privkey.pem", 32 * 1024)
    finally:
        os.close(directory)
    direct = private_ip(hostname)
    if direct and ipaddress.IPv4Address(hostname) not in network:
        raise ValueError("Il server deve appartenere alla rete privata autorizzata.")
    for checks, expected in [
        (["-checkend", "0"], b"Certificate will not expire"),
        (["-checkip" if direct else "-checkhost", hostname], b"does match certificate"),
    ]:
        certificate = subprocess.run(
            ["/usr/bin/openssl", "x509", "-noout", *checks],
            input=cert, capture_output=True, timeout=5,
        )
        if certificate.returncode or expected not in certificate.stdout:
            raise ValueError("Certificato TLS scaduto o non corrispondente al nome DNS.")
    runtime.mkdir(mode=0o700)
    try:
        settings = (Path(__file__).with_name("mobile-nginx.conf").read_text()
                    .replace("@HOSTNAME@", hostname).replace("@NETWORK@", str(network))
                    .replace("@PORT@", str(options["port"])).replace("@RUNTIME@", str(runtime)))
        # TLS clients omit SNI for IP literals. Restrict the single virtual
        # host to the configured IP via the existing Host check and LAN ACL.
        if direct:
            first = settings.index("    server {")
            second = settings.index("    server {", first + 1)
            settings = settings[:first] + settings[second:]
            settings = settings.replace(" ssl;", " ssl default_server;", 1)
        settings=settings.replace("@FUEL@",FUEL if options.get("carburante_tls") is True else "")
        assets = {
            "nginx.conf": settings.encode(), "fullchain.pem": cert,
            "privkey.pem": key,
        }
        for name, content in assets.items():
            path = runtime / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                os.fchown(stream.fileno(), uid, gid)
        os.chown(runtime, uid, gid)
    except BaseException:
        shutil.rmtree(runtime)
        raise
    return str(runtime)


def start_gateway(runtime):
    args = [NGINX, "-p", runtime + "/", "-c", "nginx.conf"]
    verified = subprocess.run([*args, "-t"], capture_output=True, timeout=5)
    if verified.returncode:
        raise ValueError("Configurazione TLS non valida. Controlla certificato e chiave dedicati.")
    return subprocess.Popen(args)

FUEL = """location = /fuel {
    allow 172.30.0.0/16;
    deny all;
    limit_req zone=per_client burst=12 nodelay;
    proxy_pass_request_headers off;
    proxy_set_header Content-Type application/json;
    proxy_set_header X-Fuel-Signature $http_x_fuel_signature;
    proxy_pass http://127.0.0.1:8101;
}"""

def private_ip(host):
    try:
        address = ipaddress.IPv4Address(host)
    except (ValueError, TypeError):
        return False
    return str(address) == host and any(address in net for net in PRIVATE_NETWORKS)


def valid_host(host):
    if private_ip(host):
        return True
    return (isinstance(host,str) and '.' in host and len(host)<=253
            and all(HOST_LABEL.fullmatch(p) for p in host.split('.')) and not host.split('.')[-1].isdigit())

def prepare(options,module,uid,gid):
    os.environ.pop('COMPANION_SETTINGS',None)
    os.environ.pop('FUEL_TLS_HOST',None)
    os.environ.pop('FUEL_TLS_ONLY',None)
    auto=module=='auto'
    if auto and options.get('rendico_tls_host'):
        os.environ['FUEL_TLS_HOST']=options['rendico_tls_host']
    if not auto and options.get('carburante_tls') is True:
        os.environ['FUEL_TLS_ONLY']='1'
    if options.get('companion') is not True:
        return
    try:
        user=options.get('utente_autorizzato','').strip()
        owner=options.get('companion_utente_id','') if auto else user
        digest=options['companion_digest']
        host=options['companion_host']
        if (not user or not valid_host(host) or not re.fullmatch('[a-f0-9]{64}',digest)
                or (auto and not re.fullmatch('[a-f0-9]{32}',owner))):
            raise ValueError()
        if auto and not valid_host(os.environ.get('FUEL_TLS_HOST')):
            raise ValueError()
        scope=__import__('hashlib').sha256(json.dumps([module,user,owner,host]).encode()).hexdigest()
        runtime=prepare_gateway(dict(options,port=8454 if auto else 8453),uid,gid)
        os.environ['COMPANION_SETTINGS']=json.dumps(dict(module=module,owner=owner,user=user,
            digest=digest,scope=scope,runtime=runtime,write=options.get('companion_scrittura') is True))
    except (KeyError,ValueError,TypeError,OSError,subprocess.SubprocessError):
        print('Companion disattivata. Verifica utente, rete, TLS e digest.', file=sys.stderr)

def start(app):
    if not os.environ.get('COMPANION_SETTINGS'):
        return
    from waitress.server import create_server
    import mobile
    config=json.loads(os.environ['COMPANION_SETTINGS'])
    runtime=config['runtime']
    try:
        server=create_server(mobile.endpoint(app,config),map={},unix_socket=runtime+'/backend.sock',
            unix_socket_perms='600',threads=2,connection_limit=16,max_request_body_size=8192,
            channel_timeout=15,expose_tracebacks=False)
        start_gateway(runtime)
        threading.Thread(target=server.run,daemon=True,name='companion').start()
    except (OSError,ValueError,subprocess.SubprocessError):
        print('Avvio Companion non riuscito. Ingress resta attivo.', file=sys.stderr)
