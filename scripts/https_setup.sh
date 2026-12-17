#!/usr/bin/env bash
# =============================================================================
#  TaleEngine: HTTPS на поддоменах вместо голого IP:ПОРТ (2.43.0).
#
#      sudo bash scripts/https_setup.sh
#
#  Что делает (по шагам, с вопросами перед опасным):
#    1. разведка: как запущен TaleEngine (systemd/docker), его порт, кто занял
#       80/443, какой веб-сервер, файрвол; и закрыт ли вход в TaleEngine;
#    2. Caddy (официальный пакет) — Let's Encrypt для обоих доменов сам и сам
#       продлевает; HTTP→HTTPS, HTTP/2 и HTTP/3. Если 80/443 уже держит nginx —
#       виртуальный хост в nginx и certbot --nginx;
#    3. ТОЛЬКО когда HTTPS отвечает — бэкенд слушает лишь 127.0.0.1 (снаружи
#       к нему не достучаться в обход HTTPS); не поднялось — откат сам;
#    4. файрвол ufw: открыты только SSH, 80/tcp, 443/tcp и 443/udp
#       (перед включением показывает, что закроется, и спрашивает).
#
#  Настройки (переменные окружения):
#    DOMAINS="app.taleengine.dev direct.taleengine.dev"   SERVICE=taleengine
#    PORT=<порт TaleEngine> (по умолчанию — найдётся сам)  YES=1 — без вопросов
# =============================================================================
set -uo pipefail

DOMAINS="${DOMAINS:-app.taleengine.dev direct.taleengine.dev}"
SERVICE="${SERVICE:-taleengine}"
PORT="${PORT:-}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
read -r -a DOMS <<< "$DOMAINS"

b() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
ok() { printf '\033[32m✔ %s\033[0m\n' "$*"; }
warn() { printf '\033[33m⚠ %s\033[0m\n' "$*"; }
die() { printf '\033[31m✘ %s\033[0m\n' "$*"; exit 1; }
ask() {
  [ "${YES:-}" = 1 ] && return 0
  local a; read -r -p "$1 [y/N] " a
  [[ "$a" =~ ^[YyДд] ]]
}
ask_always() {   # то же, но YES=1 его не отвечает (публикация без защиты входа)
  local a; read -r -p "$1 [y/N] " a
  [[ "$a" =~ ^[YyДд] ]]
}
https_ok() {   # 0 — домен отвечает по HTTPS с проверенным сертификатом
  local code
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "https://$1/" 2>/dev/null) || return 1
  [[ "$code" =~ ^[1-4][0-9][0-9]$ ]]   # сертификат проверил сам curl; любой ответ приложения — ок
}

[ "$(id -u)" = 0 ] || die "Нужен root: sudo bash $0"
command -v curl >/dev/null || apt-get install -y curl >/dev/null

# ============================== 1. разведка ==============================
b "1. Разведка"
MODE=""
if systemctl cat "$SERVICE" >/dev/null 2>&1; then
  MODE=systemd
  ok "TaleEngine — systemd-сервис «$SERVICE» ($(systemctl is-active "$SERVICE"))"
  EXEC_LINE=$(systemctl cat "$SERVICE" | grep -E '^ExecStart=.+' | tail -1 | sed 's/^ExecStart=//')
  echo "   ExecStart: $EXEC_LINE"
  PID=$(systemctl show -p MainPID --value "$SERVICE")
  if [ -z "$PORT" ] && [ "${PID:-0}" != 0 ]; then
    PORT=$(ss -ltnpH 2>/dev/null | grep "pid=$PID," | awk '{print $4}' | sed 's/.*://' | sort -u | head -1)
  fi
fi
if [ -z "$MODE" ] && command -v docker >/dev/null \
    && grep -qi -E 'tale|backend' <<< "$(docker ps --format '{{.Names}} {{.Ports}}' 2>/dev/null)"; then
  MODE=docker
  ok "TaleEngine — в Docker:"; docker ps --format '   {{.Names}}  {{.Ports}}' | grep -i -E 'tale|backend'
fi
command -v pm2 >/dev/null && { echo "   pm2:"; pm2 ls 2>/dev/null | sed 's/^/   /' | head -15; }
[ -n "$MODE" ] || die "Не нашёл TaleEngine (ни сервиса «$SERVICE», ни контейнера). Укажите: SERVICE=имя sudo bash $0"
if [ -z "$PORT" ] && [ "$MODE" = docker ]; then
  PORT=$(docker ps --format '{{.Names}} {{.Ports}}' | grep -i -E 'tale|backend' \
    | grep -oE ':[0-9]+->' | head -1 | tr -dc '0-9')
fi
if [ -z "$PORT" ]; then
  PORT=$(grep -oE -- '--port[= ]+[0-9]+' <<< "${EXEC_LINE:-}" | grep -oE '[0-9]+' | head -1)
fi
PORT="${PORT:-8000}"
ok "Порт TaleEngine: $PORT"

echo; echo "   Кто слушает порты:"
ss -tulpnH 2>/dev/null | awk '{printf "   %-5s %-28s %s\n", $1, $5, $7}'
L80=$(ss -ltnpH 'sport = :80' 2>/dev/null; ss -ltnpH 'sport = :443' 2>/dev/null)
echo; echo "   Веб-серверы: caddy=$(command -v caddy || echo нет)  nginx=$(command -v nginx || echo нет)"
echo "   Файрвол: $(command -v ufw >/dev/null && ufw status | head -1 || echo 'ufw не установлен')"

# Публичный IP и DNS.
PUBIP=$(curl -s4 --max-time 8 https://api.ipify.org || true)
for d in "${DOMS[@]}"; do
  ip=$(getent ahostsv4 "$d" | awk 'NR==1{print $1}')
  if [ "$ip" = "$PUBIP" ]; then ok "$d → $ip (этот сервер)"
  else warn "$d → ${ip:-нет записи}, а IP сервера ${PUBIP:-?}. Для выпуска сертификата запись должна указывать сюда (DNS only)."
  fi
done

# Вход в TaleEngine: без пароля/кода любой, кто найдёт адрес, тратит баланс моделей.
ST=$(curl -s --max-time 8 "http://127.0.0.1:$PORT/api/auth/status" || true)
if [ -z "$ST" ]; then
  warn "TaleEngine не ответил на 127.0.0.1:$PORT — проверьте порт (PORT=...)."
  ask "Продолжить всё равно?" || exit 1
else
  PARSED=$(python3 -c 'import json,sys; s=json.loads(sys.argv[1]); print(int(bool(s.get("accounts_enabled"))), int(bool(s.get("access_required"))), int(bool(s.get("registration_open"))))' "$ST" 2>/dev/null) \
    || die "На 127.0.0.1:$PORT отвечает не TaleEngine (или старая версия). Обновите (git pull) или укажите PORT=..."
  read -r ACC CODE REG <<< "$PARSED"
  if [ "$ACC" = 1 ]; then
    ok "Вход: режим аккаунтов (логин/пароль)."
    [ "$REG" = 1 ] && warn "Регистрация ОТКРЫТА — любой заведёт аккаунт. Закройте: ⚙ → Админ → «Открытая регистрация»."
  elif [ "$CODE" = 1 ]; then
    ok "Вход: код доступа."
  else
    warn "ВХОД В TaleEngine ОТКРЫТ: ни аккаунтов, ни кода доступа. Кто угодно в интернете сможет"
    warn "писать моделям за ваш счёт. Включите до публикации: ⚙ → Админ → «Безопасность» →"
    warn "«Режим аккаунтов» (или «Код доступа»), либо ACCESS_CODE=... в $REPO/.env."
    ask_always "Всё равно публиковать без защиты входа?" || die "Остановился. Включите защиту входа и запустите снова."
  fi
fi

# ============================== 2. HTTPS ==============================
b "2. Обратный прокси и сертификаты"
USE=caddy
if grep -q '"nginx' <<< "$L80"; then
  USE=nginx; ok "80/443 уже держит nginx — добавлю виртуальный хост и выпущу сертификат certbot."
elif [ -n "$L80" ] && ! grep -q '"caddy' <<< "$L80"; then
  echo "$L80"; die "80/443 занят не nginx и не Caddy — разберитесь с ним и запустите снова."
fi

if [ "$USE" = caddy ]; then
  if ! command -v caddy >/dev/null; then
    echo "   Ставлю Caddy (официальный репозиторий)…"
    apt-get update >/dev/null || die "apt-get update не прошёл"
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg >/dev/null \
      || die "Не установились пакеты для репозитория Caddy"
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
    apt-get update >/dev/null && apt-get install -y caddy >/dev/null || die "Caddy не установился"
  fi
  ok "Caddy $(caddy version | awk '{print $1}')"
  SITE=/etc/caddy/taleengine.caddy
  SITES=$(IFS=,; echo "${DOMS[*]}" | sed 's/,/, /g')
  cat > "$SITE" <<EOF
# TaleEngine — создано scripts/https_setup.sh. Сертификаты Let's Encrypt Caddy
# выпускает и продлевает сам; http:// перенаправляется на https://.
$SITES {
	request_body {
		max_size 500MB
	}
	header {
		# Приватный инстанс — не в поисковую выдачу.
		X-Robots-Tag "noindex, nofollow"
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "strict-origin-when-cross-origin"
		-Server
	}
	# WebSocket (Upgrade/Connection), X-Forwarded-For и X-Forwarded-Proto Caddy
	# пробрасывает сам. flush_interval -1 — стрим ответа модели (SSE) без буфера.
	reverse_proxy 127.0.0.1:$PORT {
		flush_interval -1
		transport http {
			dial_timeout 10s
			response_header_timeout 600s
			read_timeout 600s
			write_timeout 600s
		}
	}
}
EOF
  CF=/etc/caddy/Caddyfile
  BAK=""
  if [ -f "$CF" ] && grep -q 'import /etc/caddy/taleengine.caddy' "$CF"; then
    :
  elif [ ! -s "$CF" ] || grep -q 'root \* /usr/share/caddy' "$CF"; then
    [ -f "$CF" ] && { BAK="$CF.bak-$(date +%Y%m%d-%H%M%S)"; cp "$CF" "$BAK"; }
    printf 'import /etc/caddy/taleengine.caddy\n' > "$CF"     # стандартная заглушка Caddy — заменяем
  else
    BAK="$CF.bak-$(date +%Y%m%d-%H%M%S)"; cp "$CF" "$BAK"
    printf '\nimport /etc/caddy/taleengine.caddy\n' >> "$CF"  # чужие сайты остаются как были
  fi
  if ! caddy validate --config "$CF" --adapter caddyfile >/dev/null 2>&1; then
    caddy validate --config "$CF" --adapter caddyfile 2>&1 | tail -5
    if [ -n "$BAK" ]; then cp "$BAK" "$CF"; else rm -f "$CF"; fi
    rm -f "$SITE"
    die "Caddyfile с ошибкой — вернул прежний, другие сайты Caddy не тронуты."
  fi
  systemctl enable caddy >/dev/null 2>&1
  systemctl restart caddy || die "Caddy не запустился: journalctl -u caddy -n 50"
  ok "Caddy настроен: $SITE"
else
  command -v certbot >/dev/null || apt-get install -y certbot python3-certbot-nginx >/dev/null
  if [ -d /etc/nginx/sites-enabled ] && grep -rq 'sites-enabled' /etc/nginx/nginx.conf; then
    NG=/etc/nginx/sites-available/taleengine; LINK=/etc/nginx/sites-enabled/taleengine
  else
    NG=/etc/nginx/conf.d/taleengine.conf; LINK=""   # nginx с nginx.org: sites-* нет
  fi
  cat > "$NG" <<EOF || die "Не записал $NG"
# TaleEngine — создано scripts/https_setup.sh (сертификат добавит certbot --nginx).
map \$http_upgrade \$te_connection { default upgrade; '' close; }
server {
    listen 80;
    server_name ${DOMS[*]};
    client_max_body_size 500M;
    add_header X-Robots-Tag "noindex, nofollow" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$te_connection;
        proxy_buffering off;
        proxy_cache off;
        proxy_request_buffering off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
EOF
  [ -n "$LINK" ] && { ln -sf "$NG" "$LINK" || die "Не создал $LINK"; }
  nginx -t || { rm -f "$NG" ${LINK:+"$LINK"}; die "nginx -t не прошёл — убрал $NG, nginx как был"; }
  systemctl reload nginx
  CB_D=(); for d in "${DOMS[@]}"; do CB_D+=(-d "$d"); done
  certbot --nginx "${CB_D[@]}" --non-interactive --agree-tos --register-unsafely-without-email --redirect \
    || die "certbot не выпустил сертификат (DNS должен указывать сюда, режим DNS only)"
  ok "nginx + certbot настроены: $NG"
fi

echo "   Жду сертификаты…"
for d in "${DOMS[@]}"; do
  for _ in $(seq 1 24); do https_ok "$d" && break; sleep 5; done
  https_ok "$d" && ok "https://$d отвечает" \
    || die "https://$d не отвечает. Логи: journalctl -u caddy -n 80 (или nginx). Бэкенд пока НЕ трогал."
done

# ==================== 3. бэкенд только на 127.0.0.1 ====================
b "3. Бэкенд TaleEngine — только 127.0.0.1:$PORT"
WD=""
[ "$MODE" = systemd ] && WD=$(systemctl show -p WorkingDirectory --value "$SERVICE" 2>/dev/null)
ENVF="${WD:-$REPO}/.env"
if [ -f "$ENVF" ]; then
  cp "$ENVF" "$ENVF.bak-$(date +%Y%m%d-%H%M%S)"
  ORIGINS=$(printf 'https://%s,' "${DOMS[@]}"); ORIGINS="${ORIGINS%,}"
  if grep -q '^CORS_ORIGINS=' "$ENVF"; then sed -i "s#^CORS_ORIGINS=.*#CORS_ORIGINS=$ORIGINS#" "$ENVF"
  else printf '\nCORS_ORIGINS=%s\n' "$ORIGINS" >> "$ENVF"; fi
  ok "$ENVF: CORS_ORIGINS=$ORIGINS"
fi

if [ "$MODE" = systemd ]; then
  DROP=/etc/systemd/system/$SERVICE.service.d
  mkdir -p "$DROP"
  # Файл окружения подключается ПОСЛЕДНИМ (zz-…): его HOST сильнее и
  # Environment=, и .env/EnvironmentFile самого сервиса, и override.conf.
  printf 'HOST=127.0.0.1\nFORWARDED_ALLOW_IPS=127.0.0.1\n' > "$DROP/https-loopback.env"
  {
    echo "# создано scripts/https_setup.sh: снаружи — только через HTTPS-прокси"
    echo "[Service]"
    echo "EnvironmentFile=$DROP/https-loopback.env"
    if grep -qE -- '--host[= ]' <<< "${EXEC_LINE:-}"; then
      echo "ExecStart="
      echo "ExecStart=$(sed -E "s/--host[= ]+[^ \"']+/--host 127.0.0.1/" <<< "$EXEC_LINE")"
    fi
  } > "$DROP/zz-https-loopback.conf"
  rm -f "$DROP/10-https-loopback.conf"
  systemctl daemon-reload
  systemctl restart "$SERVICE"
  # До 3 минут: после git pull start.sh может доставлять зависимости.
  for _ in $(seq 1 90); do curl -s --max-time 3 "http://127.0.0.1:$PORT/api/health" >/dev/null && break; sleep 2; done
  BIND=$(ss -ltnH "sport = :$PORT" | awk '{print $4}')
  echo "   Слушает: $BIND"
  if grep -qvE '^(127\.0\.0\.1|\[::1\]):' <<< "$BIND" || ! https_ok "${DOMS[0]}"; then
    warn "После перевода на 127.0.0.1 что-то не так — откатываю."
    rm -f "$DROP/zz-https-loopback.conf" "$DROP/https-loopback.env"; systemctl daemon-reload; systemctl restart "$SERVICE"
    die "Откатил. Пришлите вывод: systemctl cat $SERVICE; ss -ltnp | grep $PORT"
  fi
  ok "Бэкенд слушает только 127.0.0.1:$PORT"
  # Всё в фоне и само после перезагрузки сервера. «systemctl restart $SERVICE»
  # работает как раньше: настройка 127.0.0.1 лежит в drop-in и подхватывается.
  systemctl enable "$SERVICE" >/dev/null 2>&1 && ok "Автозапуск $SERVICE после перезагрузки — включён"
else
  warn "Docker: в docker-compose.yml поменяйте ports на \"127.0.0.1:$PORT:8000\" и выполните docker compose up -d."
  warn "Docker обходит ufw — без этой правки порт $PORT останется открыт наружу."
fi

# ============================== 4. файрвол ==============================
b "4. Файрвол: SSH, 80/tcp, 443/tcp, 443/udp"
command -v ufw >/dev/null || apt-get install -y ufw >/dev/null
# Порты SSH — отовсюду, где их видно (на Ubuntu 24.04 сокет держит systemd, а не sshd).
CUR=$(ss -tnpH state established 2>/dev/null | grep -E '"sshd(-session)?"' | awk '{print $3}' | sed 's/.*://' | sort -u)
SSHP=$( { echo 22
          ss -ltnpH 2>/dev/null | grep '"sshd"' | awk '{print $4}' | sed 's/.*://'
          sshd -T 2>/dev/null | awk '$1=="port"{print $2}'
          systemctl show ssh.socket -p Listen --value 2>/dev/null | grep -oE ':?[0-9]+ ' | tr -dc '0-9\n '
          echo "$CUR"; } | tr ' ' '\n' | grep -E '^[0-9]+$' | sort -un | tr '\n' ' ')
for p in $CUR; do
  grep -qw "$p" <<< "$SSHP" || die "Текущая SSH-сессия на порту $p, его нет в списке — файрвол не включаю."
done
echo "   Снаружи останутся открыты: SSH ($SSHP), 80/tcp, 443/tcp, 443/udp."
echo "   Закроются (слушают не только localhost):"
ss -tulnH 2>/dev/null | awk '{print $1, $5}' | grep -vE ' (127\.|\[::1\]|\[::ffff:127\.)' \
  | awk '{n=split($2,a,":"); print "     " $1 " " a[n]}' | sort -u \
  | grep -vE " (80|443$(for p in $SSHP; do printf '|%s' "$p"; done))$" || echo "     — ничего"
if ask "Включить файрвол с этими правилами?"; then
  for p in $SSHP; do ufw allow "$p/tcp" >/dev/null; done
  ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; ufw allow 443/udp >/dev/null
  ufw delete allow "$PORT/tcp" >/dev/null 2>&1; ufw delete allow "$PORT" >/dev/null 2>&1
  if [ "$MODE" = docker ]; then
    # Контейнер ходит к LiteLLM на хосте (host.docker.internal:4000) — это входящий трафик хоста.
    ufw allow from 172.16.0.0/12 to any port 4000 proto tcp >/dev/null
    warn "Порты, опубликованные Docker (ports: в compose), ufw НЕ закрывает — проверьте их отдельно."
  fi
  ufw default deny incoming >/dev/null; ufw default allow outgoing >/dev/null
  ufw --force enable >/dev/null
  ok "ufw включён:"; ufw status | sed 's/^/   /'
else
  warn "Файрвол не трогал."
fi

# ============================== 5. проверка ==============================
b "5. Проверка"
for d in "${DOMS[@]}"; do
  echo "--- curl -I https://$d"
  curl -sS -o /dev/null -D - --max-time 15 "https://$d/" | head -12
  echo | openssl s_client -connect "$d:443" -servername "$d" 2>/dev/null \
    | openssl x509 -noout -issuer -enddate 2>/dev/null | sed 's/^/   /'
done
cat <<EOF

Готово. Дальше:
  • С телефона (мобильный интернет) откройте http://${PUBIP:-IP}:$PORT — должно НЕ открываться.
  • Cloudflare для ${DOMS[0]}: SSL/TLS → «Full (strict)», Network → WebSockets: On,
    затем включите оранжевое облако. «Always Use HTTPS» лучше не включать (Caddy
    перенаправляет сам, а продление сертификата идёт через http:// порт 80).
  • ${DOMS[1]:-} — оставьте серым (DNS only): прямой вход в обход Cloudflare.
EOF
