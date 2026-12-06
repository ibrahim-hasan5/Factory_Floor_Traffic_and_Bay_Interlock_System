#!/usr/bin/env bash
# Render build step (free-plan compatible).
#
# Render's free compute plan does not expose preDeployCommand, so migrations
# run during the build. On a paid plan, move the migrate line to
# preDeployCommand and keep the build command limited to install + collectstatic.
set -euo pipefail

cd "$(dirname "$0")/.."

python -m pip install --upgrade pip
pip install -r requirements.txt

python manage.py collectstatic --noinput

if [ "${RUN_MIGRATIONS_ON_BUILD:-1}" = "1" ]; then
  python manage.py migrate --noinput
fi

echo "Render build complete."
