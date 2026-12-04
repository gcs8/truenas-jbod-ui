"""Feed synthetic answers to the downloaded installer only after its terminal echo is disabled."""
import errno
import os
import pty
import select
import sys
import termios
import time


def run():
    answer = b'synthetic recovery phrase'
    pid, fd = pty.fork()
    if not pid:
        os.execl('./install.sh', './install.sh')
    pending = b''
    count = 0
    deadline = time.monotonic() + 20
    try:
        while True:
            timeout = deadline - time.monotonic()
            if timeout <= 0 or not select.select([fd], [], [], timeout)[0]:
                raise AssertionError('Installer did not finish its terminal prompt.')
            try:
                block = os.read(fd, 8192)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not block:
                break
            pending += block
            if answer in pending:
                raise AssertionError('The backup passphrase appeared in terminal output.')
            if b'(typing is hidden): ' in pending:
                assert not termios.tcgetattr(fd)[3] & termios.ECHO
                count += 1
                os.write(fd, answer + b'\n')
                pending = b''
        _, status = os.waitpid(pid, 0)
        if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
            raise AssertionError('Advanced installer failed: ' + pending.decode(errors='replace')[-1000:])
        assert count == int(sys.argv[1]), f'Unexpected number of passphrase prompts: {count}'
    finally:
        os.close(fd)


if __name__ == '__main__':
    run()
