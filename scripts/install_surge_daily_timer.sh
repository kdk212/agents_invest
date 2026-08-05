#!/usr/bin/env bash
# EC2에 SURGE30 매일 08:00(KST) 추천 타이머를 설치한다.
#
#   sudo APP_DIR=/opt/agents_invest bash scripts/install_surge_daily_timer.sh
#
# 08시에는 당일 시세가 없다. 직전 거래일 종가로 뽑고 당일 시가 매수를 가정하므로,
# 장 시작 전에 결과를 손에 쥐는 것이 목적이다.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/agents_invest}"
PYTHON="${PYTHON:-$APP_DIR/.venv/bin/python}"
RUN_TIME="${RUN_TIME:-08:00:00}"

if [ ! -x "$PYTHON" ]; then
  echo "python 실행 파일을 찾을 수 없습니다: $PYTHON" >&2
  exit 1
fi

cat >/etc/systemd/system/agents-invest-surge-daily.service <<SERVICE
[Unit]
Description=SURGE30 daily KOSPI/KOSDAQ recommendation (1-month +30% candidates)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$APP_DIR
EnvironmentFile=-$APP_DIR/config/runtime.env
Environment=TZ=Asia/Seoul
ExecStart=$PYTHON $APP_DIR/scripts/surge_daily_recommend.py --source krx --telegram --verbose
SERVICE

cat >/etc/systemd/system/agents-invest-surge-daily.timer <<TIMER
[Unit]
Description=Run SURGE30 daily recommendation at ${RUN_TIME} KST on trading days

[Timer]
OnCalendar=Mon..Fri *-*-* ${RUN_TIME}
Persistent=true
Unit=agents-invest-surge-daily.service

[Install]
WantedBy=timers.target
TIMER

# 월 1회 모델 재학습. 시장이 바뀌면 규칙도 갈아야 한다.
cat >/etc/systemd/system/agents-invest-surge-mine.service <<SERVICE
[Unit]
Description=SURGE30 monthly rule mining and walk-forward backtest
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$APP_DIR
EnvironmentFile=-$APP_DIR/config/runtime.env
Environment=TZ=Asia/Seoul
TimeoutStartSec=21600
ExecStart=$PYTHON $APP_DIR/scripts/surge_mine_rules.py --source krx --panel-cache $APP_DIR/data/surge_panel --verbose
ExecStart=$PYTHON $APP_DIR/scripts/surge_backtest.py --source krx --panel-cache $APP_DIR/data/surge_panel --verbose
SERVICE

cat >/etc/systemd/system/agents-invest-surge-mine.timer <<'TIMER'
[Unit]
Description=Run SURGE30 rule mining monthly

[Timer]
OnCalendar=*-*-01 04:00:00
Persistent=true
Unit=agents-invest-surge-mine.service

[Install]
WantedBy=timers.target
TIMER

systemctl daemon-reload
systemctl enable --now agents-invest-surge-daily.timer
systemctl enable --now agents-invest-surge-mine.timer
systemctl list-timers 'agents-invest-surge-*' --no-pager
