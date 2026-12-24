 #!/bin/zsh

if ! ping -c 1 -W 2 8.8.8.8 > /dev/null; then
  echo "Ping to 8.8.8.8 failed. Aborting speedtest."
  exit 1
fi

zsh -c 'speedtest-cli --simple 2> >(grep -vE "utcnow|DeprecationWarning")'
