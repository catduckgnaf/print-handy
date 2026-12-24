# dev.sh <name> <tree> <port> <mcus> <speed>
cd ~/ph-rig/vklipper
docker rm -f vk-dev-${7:-$1} >/dev/null 2>&1
mkdir -p dev/${7:-$1}; N=${7:-$1}; rm -rf dev/$N/*; cp -r rig/$1/. rig/moonraker.conf dev/${7:-$1}/
docker run -d --name vk-dev-${7:-$1} -p $3:7125 -e MCUS="$4" -e SIM_SPEED=$5 --entrypoint /rig/entry.sh --user printer \
 -v $PWD/dev/${7:-$1}:/rig/config:z -v $PWD/rig/entry.sh:/rig/entry.sh:z -v $PWD/build/out-$2/klipper.elf:/rig/klipper.elf:z \
 -v $PWD/build/$2:/home/printer/klipper:z ${6:-} vklipper-dev >/dev/null
sleep 14; curl -s localhost:$3/printer/info | cut -c1-400; echo
