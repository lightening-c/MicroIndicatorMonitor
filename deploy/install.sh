#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOMAIN="indicator.micro.shuliquant.com"
SERVICE="micro-indicator-monitor"

getent group microapp >/dev/null || groupadd --system microapp
if ! getent passwd microapp >/dev/null; then
  useradd --system --no-create-home --home-dir "$BASE_DIR" --shell /usr/sbin/nologin --gid microapp microapp
fi
usermod -g microapp microapp
setfacl -m u:microapp:--x /root
chown -R microapp:microapp "$BASE_DIR/data"
chmod 2770 "$BASE_DIR/data"

install -d -o root -g root -m 0755 /var/www/acme
if [[ ! -s "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]]; then
  install -o root -g root -m 0644 "$BASE_DIR/deploy/$DOMAIN-http-bootstrap.nginx" "/etc/nginx/sites-available/$DOMAIN"
  ln -sfn "/etc/nginx/sites-available/$DOMAIN" "/etc/nginx/sites-enabled/$DOMAIN"
  nginx -t
  systemctl reload nginx
  certbot certonly --webroot -w /var/www/acme -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email
fi

install -o root -g root -m 0644 "$BASE_DIR/deploy/$SERVICE.service" "/etc/systemd/system/$SERVICE.service"
install -o root -g root -m 0644 "$BASE_DIR/deploy/$DOMAIN.nginx" "/etc/nginx/sites-available/$DOMAIN"
ln -sfn "/etc/nginx/sites-available/$DOMAIN" "/etc/nginx/sites-enabled/$DOMAIN"
nginx -t
systemctl reload nginx
systemctl daemon-reload
systemctl enable --now "$SERVICE.service"
