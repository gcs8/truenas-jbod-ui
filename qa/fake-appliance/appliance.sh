#!/bin/sh
# Only inside a fresh image, with a per-run password on stdin and no volumes.
set -eu
cd /opt/fixture
case "$1" in
    inventory)
        # Never enumerate the underlying runner's devices.
        case "$SSH_ORIGINAL_COMMAND" in
            *lsblk*) printf '%s\n' '{"blockdevices":[]}' ;;
        esac
        exit 0 ;;
    includedir)
        printf '@includedir /etc/sudoers.d\n' >> /etc/sudoers
        exit ;;
    enable)
        # Rotate the disposable host key on the existing port at reload.
        ssh-keygen -q -t ed25519 -N '' -f /run/robot_next
        mv /run/robot_next /run/robot_host
        mv /run/robot_next.pub /run/robot_host.pub
        printf '\nMatch User root\n    PasswordAuthentication yes\n    PermitRootLogin yes\n' >> /run/robot.conf
        /usr/sbin/sshd -t -f /run/robot.conf
        kill -HUP "$(cat /run/robot.pid)"
        exit ;;
    core)
        ln -s /opt/fixture/midclt.py /usr/local/bin/midclt
        printf '#!/bin/sh\necho FreeBSD\n' > /usr/local/bin/uname
        chmod 755 /usr/local/bin/uname ;;
    scale)
        ln -s /opt/fixture/midclt.py /usr/bin/midclt
        useradd -m -s /bin/sh jbodmap ;;
    linux)
        # kmod is not needed: the only sg node is the fixture's /dev/null alias.
        printf '#!/bin/sh\nexit 1\n' > /usr/bin/sg_ses
        chmod 755 /usr/bin/sg_ses ;;
    *) exit 2 ;;
esac
# Start without an includedir, as on SCALE. Only the Linux test adds one.
printf 'root ALL=(ALL:ALL) ALL\n' > /etc/sudoers
printf '%s\n' "$1" > /run/robot-platform
touch /run/robot-calls
ssh-keygen -q -t ed25519 -N '' -f /run/robot_host
cat > /run/robot.conf <<'EOF'
AddressFamily inet
HostKey /run/robot_host
PidFile /run/robot.pid
LogLevel DEBUG
UsePAM yes
KbdInteractiveAuthentication no
PasswordAuthentication no
PermitRootLogin prohibit-password
DisableForwarding yes
AllowUsers root jbodmap
Match User jbodmap
    ForceCommand /opt/fixture/appliance.sh inventory
EOF
exec /usr/sbin/sshd -D -E /run/robot.log -f /run/robot.conf
