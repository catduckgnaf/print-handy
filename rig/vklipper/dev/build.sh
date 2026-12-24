cd ~/ph-rig/vklipper
for t in ${*:-klipper u1-klipper}; do (
 docker run --rm --user root --entrypoint rm -v $PWD/build:/b vklipper-dev -rf /b/$t; cp -r src/$t build/$t
 docker run --rm -u root --entrypoint sh -v $PWD/build/$t:/k:z -v $PWD/rig/simmcu:/simmcu:z -v $PWD/build:/o:z vklipper-dev -c "git config --global --add safe.directory /k; /simmcu/apply.sh /k /o/out-$t && chown -R 1000:1000 /k /o/out-$t" 2>&1 | grep -E "rror|warning: impl|Assert" | head; ls -la build/out-$t | tail -1 ) & done; wait
