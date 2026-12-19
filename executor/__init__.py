"""MailRouter Executor – runs configured commands when an authorised MailRouter instance calls its webhook.

How a request flows through the modules:
  server.py        HTTPS server: access list, HMAC signature check, routing (/v1/…, /api/prtg, /api/health)
  access.py        access.txt – which addresses may connect at all
  security.py      signatures, secrets, TLS certificate and fingerprint
  config.py        config.yaml: clients, commands, monitoring – loaded and validated once at start
  runner.py        one job per request: job folder, placeholders, start without a shell, timeout
  monitoring.py    figures and health verdict for PRTG / other monitoring
  client.py        the client side of the protocol (used by "python -m executor test")
  mailtool.py      stand-alone helper for scripts: read subject, addresses, attachments … from the mail
  __main__.py      command line (init, add-client, check, run, service …)
  service.py / service_linux.py   Windows service / systemd unit

The data folder (config.yaml, access.txt, tls/, scripts/, jobs/, executor.log) is described in __main__.py.
"""
__version__ = "1.7.4"
