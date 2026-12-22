#!/data/data/com.termux/files/usr/bin/bash
# One-tap open: opens the current one-time login link in the browser.
# First open plants the device cookie; after that the normal shortcut
# works on its own. Point a Termux:Widget home-screen shortcut at this
# script (or just run: bash termux/open.sh) whenever the browser asks
# for the login link again. The link file lives in the program's
# private data folder and is refreshed on every start and every login.
cd "$(dirname "$0")/.." || exit 1
LINK_FILE="data/login-link.txt"
if [ ! -f "$LINK_FILE" ]; then
  echo "البرنامج مش شغال لسه — شغّله الأول: bash termux/run.sh"
  exit 1
fi
URL="$(head -n 1 "$LINK_FILE" | tr -d ' \t\r\n')"
case "$URL" in
  http://127.0.0.1:*/login?code=*) ;;
  *) echo "رابط الدخول مش جاهز — شغّل البرنامج الأول: bash termux/run.sh"; exit 1 ;;
esac
if command -v termux-open-url >/dev/null 2>&1; then
  termux-open-url "$URL"
else
  echo "افتح الرابط ده في المتصفح مرة واحدة:"
  echo "$URL"
fi
