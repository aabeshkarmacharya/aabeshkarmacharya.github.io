# Installs pg-signoff in the demo shop the first time, and prints two tokens.
set -e
run() { python -c "import psycopg, sys; psycopg.connect('$SIGNOFF_OWNER_DSN', autocommit=True).execute(sys.stdin.read().encode())"; }
there=$(python -c "import psycopg; print(psycopg.connect('$SIGNOFF_OWNER_DSN').execute(\"select to_regnamespace('signoff')\").fetchone()[0] or '')")
if [ -z "$there" ]; then
  echo "create role signoff_server login password 'demo'; create role signoff_agent login password 'demo'" | run
  pg-signoff install
  run < /demo/grants.sql
  pg-signoff doctor
  echo "A reviewer's token, to sign in with:  $(pg-signoff add reviewer Rita)"
  echo "An agent's token, for /mcp:           $(pg-signoff add agent claude)"
else
  pg-signoff doctor
  echo "For a new token:  docker compose exec web pg-signoff add reviewer Rita"
fi
