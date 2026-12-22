#!/bin/sh
# Smart-HTTP Git server for the Git stack checks (runs in python:3.13-alpine, throwaway).
set -e
apk add -q --no-cache git git-daemon
mkdir -p /srv/cgi-bin /srv/git && cd /srv
cat > cgi-bin/git <<'CGI'
#!/bin/sh
export GIT_PROJECT_ROOT=/srv/git GIT_HTTP_EXPORT_ALL=1
# the CGI runs as nobody, without root's git configuration
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*'
exec /usr/libexec/git-core/git-http-backend
CGI
chmod +x cgi-bin/git
git config --global user.name lab; git config --global user.email lab@example.test
git config --global safe.directory '*'; git config --global init.defaultBranch main
git init -q --bare git/app.git; git clone -q git/app.git work 2>/dev/null
touch /srv/ready
# an argument is another server script (sequences.py: a second port that asks for a login)
[ -n "$1" ] && exec python3 -W ignore "$1"
exec python3 -W ignore -m http.server --cgi 80
