/* Fork CI only. Exercise the installed CUPS socket backend on loopback. */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef SOCKET_BACKEND
#  define SOCKET_BACKEND "/usr/lib/cups/backend/socket"
#endif
#ifndef APP_SOCKET
#  define APP_SOCKET "/usr/libexec/ps-printer-app/backend/socket"
#endif
#ifndef PROBE_LOG
#  define PROBE_LOG "/tmp/ps43-socket.log"
#endif

static void fail(const char *what)
{
  perror(what);
  exit(125);
}

static void channel(int fd, int target)
{
  if (dup2(fd, target) < 0 || fcntl(target, F_SETFL, O_NONBLOCK) < 0)
    fail("CUPS channel");
  if (fd != target)
    close(fd);
}

int main(int argc, char **argv)
{
  int direct = argc == 2 && !strcmp(argv[1], "--direct");
  int back[2], side[2], status;
  struct timespec start, finish;
  if (clock_gettime(CLOCK_MONOTONIC, &start))
    fail("clock");
  FILE *log = stderr;
  const char *uri = getenv("DEVICE_URI");

  if (direct)
  {
    if (!uri || strncmp(uri, "socket://127.0.0.1:", strlen("socket://127.0.0.1:")))
      return 125;
    if (pipe(back) || socketpair(AF_UNIX, SOCK_STREAM, 0, side))
      fail("CUPS channels");
  }
  else if (argc == 6)
  {
    /* The diagnostic queue alone uses this wrapper. Leave stdin untouched. */
    struct pollfd input = {STDIN_FILENO, POLLIN, 0};
    int back_open = fcntl(3, F_GETFD) >= 0;
    int side_open = fcntl(4, F_GETFD) >= 0;
    int pending = -1;
    log = fopen(PROBE_LOG, "a");
    if (!log || fcntl(fileno(log), F_SETFD, FD_CLOEXEC) < 0)
      fail("probe log");
    fprintf(log, "socket started uid=%ld fd3=%d fd4=%d\n",
            (long)getuid(), back_open, side_open);
    fflush(log);
    int ready = poll(&input, 1, 2000);
    if (ready > 0 && ioctl(STDIN_FILENO, FIONREAD, &pending) < 0)
      pending = -1;
    fprintf(log, "stdin poll=%d events=%d first_pending_bytes=%d\n",
            ready, input.revents, pending);
    fflush(log);
  }
  else
  {
    /* Preserve backend discovery and file-mode calls. */
    execv(SOCKET_BACKEND, argv);
    fail("exec socket");
  }

  pid_t pid = fork();
  if (pid < 0)
    fail("fork");
  if (!pid)
  {
    if (direct)
    {
      /* The parent holds the peers open until the backend exits. */
      close(back[0]);
      close(side[0]);
      channel(back[1], 3);
      channel(side[1], 4);
      alarm(20);
      execl(APP_SOCKET, uri, "1", "tester", "PS43 direct", "1", "", (char *)NULL);
    }
    else
      execv(SOCKET_BACKEND, argv);
    fail("exec socket");
  }

  if (direct)
  {
    close(back[1]);
    close(side[1]);
  }
  else
  {
    close(STDIN_FILENO);
    if (fileno(log) != 3)
      close(3);
    if (fileno(log) != 4)
      close(4);
  }

  while (waitpid(pid, &status, 0) < 0)
    if (errno != EINTR)
      fail("waitpid");
  int result = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
  if (clock_gettime(CLOCK_MONOTONIC, &finish))
    fail("clock");
  fprintf(log, "socket exit=%d elapsed=%.3fs\n", result,
          (finish.tv_sec - start.tv_sec) + (finish.tv_nsec - start.tv_nsec) / 1e9);
  return result;
}
