#!/usr/bin/env bash
set -euxo pipefail
export DEBIAN_FRONTEND=noninteractive

sudo install -m0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo tee /etc/apt/keyrings/docker.asc >/dev/null
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt-get update -qq
sudo apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-compose-plugin stress-ng
sudo usermod -aG docker "$USER"

FV=1.75.2
curl -fsSL -o /tmp/fortio.deb \
  "https://github.com/fortio/fortio/releases/download/v${FV}/fortio_${FV}_amd64.deb"
sudo dpkg -i /tmp/fortio.deb

curl -LsSf https://astral.sh/uv/install.sh | sh

echo "SETUP_DONE"
