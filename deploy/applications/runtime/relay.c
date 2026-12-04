/* Build on the runner's Linux architecture: gcc -O2 -Wall -Wextra -static -o publish-relay relay.c */
#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

enum {
    APP_PORT = 8080,
    BUFFER_BYTES = 16384,
    TIMEOUT_MILLISECONDS = 12000,
    IDLE_MILLISECONDS = 300000,
    EXCHANGE_BYTES = 2 * 1024 * 1024,
};

struct buffer {
    char bytes[BUFFER_BYTES + sizeof(uint32_t)];
    size_t offset;
    size_t size;
    bool eof;
};

struct request_frames {
    uint32_t header;
    size_t header_size;
    size_t remaining;
    size_t total;
    bool ended;
};

static long long monotonic_milliseconds(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return -1;
    return (long long)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int wait_ready(struct pollfd *fds, nfds_t count, long long deadline)
{
    for (;;) {
        const long long now = monotonic_milliseconds();
        if (now < 0 || now >= deadline)
            return -1;
        const int ready = poll(fds, count, (int)(deadline - now));
        if (ready > 0)
            return 0;
        if (ready == 0 || errno != EINTR)
            return -1;
    }
}

static int set_nonblocking(int fd)
{
    const int flags = fcntl(fd, F_GETFL);
    if (flags < 0)
        return -1;
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

static bool would_retry(void)
{
    return errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK;
}

static int fill(int source, struct buffer *buffer)
{
    const ssize_t count = read(source, buffer->bytes, BUFFER_BYTES);
    if (count < 0)
        return would_retry() ? 0 : -1;
    buffer->offset = 0;
    buffer->size = (size_t)count;
    buffer->eof = count == 0;
    return 0;
}

static int flush(int destination, struct buffer *buffer)
{
    const ssize_t count = write(destination, buffer->bytes + buffer->offset, buffer->size);
    if (count < 0)
        return would_retry() ? 0 : -1;
    buffer->offset += (size_t)count;
    buffer->size -= (size_t)count;
    return 0;
}

static int connect_loopback(int socket_fd, long long deadline)
{
    struct sockaddr_in address = {
        .sin_family = AF_INET,
        .sin_port = htons(APP_PORT),
    };
    if (inet_pton(AF_INET, "127.0.0.1", &address.sin_addr) != 1)
        return -1;
    if (connect(socket_fd, (const struct sockaddr *)&address, sizeof(address)) == 0)
        return 0;
    if (errno != EINPROGRESS && errno != EINTR)
        return -1;
    struct pollfd pending = {.fd = socket_fd, .events = POLLOUT};
    if (wait_ready(&pending, 1, deadline) < 0)
        return -1;
    int error;
    socklen_t size = sizeof(error);
    if (getsockopt(socket_fd, SOL_SOCKET, SO_ERROR, &error, &size) < 0 || error != 0)
        return -1;
    return 0;
}

static int relay(int socket_fd, long long deadline)
{
    struct buffer request = {0};
    struct buffer response = {0};
    bool wrote_eof = false;

    while (!response.eof || response.size > 0) {
        if (request.eof && request.size == 0 && !wrote_eof) {
            /* Send EOF only after all request bytes are written. */
            (void)shutdown(socket_fd, SHUT_WR);
            wrote_eof = true;
        }

        const short receive = !response.eof && response.size == 0 ? POLLIN : 0;
        const short send = request.size > 0 ? POLLOUT : 0;
        struct pollfd fds[] = {
            {.fd = !request.eof && request.size == 0 ? STDIN_FILENO : -1, .events = POLLIN},
            {.fd = receive || send ? socket_fd : -1, .events = receive | send},
            {.fd = response.size > 0 ? STDOUT_FILENO : -1, .events = POLLOUT},
        };
        if (wait_ready(fds, sizeof(fds) / sizeof(fds[0]), deadline) < 0)
            return -1;
        if (fds[0].revents & (POLLERR | POLLNVAL) ||
            fds[1].revents & POLLNVAL ||
            fds[2].revents & (POLLERR | POLLHUP | POLLNVAL))
            return -1;
        if ((fds[2].revents & POLLOUT) && flush(STDOUT_FILENO, &response) < 0)
            return -1;
        if ((fds[0].revents & (POLLIN | POLLHUP)) && fill(STDIN_FILENO, &request) < 0)
            return -1;
        if (receive && (fds[1].revents & (POLLIN | POLLHUP | POLLERR)) &&
            fill(socket_fd, &response) < 0)
            return -1;
        if (send && (fds[1].revents & (POLLOUT | POLLHUP | POLLERR)) &&
            flush(socket_fd, &request) < 0) {
            /* An early HTTP response can close its request side first. */
            request.size = 0;
            request.eof = true;
        }
    }
    return 0;
}

static int receive_request(struct request_frames *frames, struct buffer *request)
{
    if (frames->remaining) {
        const ssize_t count = read(STDIN_FILENO, request->bytes, frames->remaining);
        if (count <= 0)
            return count < 0 && would_retry() ? 0 : -1;
        request->offset = 0;
        request->size = (size_t)count;
        frames->remaining -= (size_t)count;
        return 0;
    }

    const ssize_t count = read(STDIN_FILENO, (char *)&frames->header + frames->header_size,
                               sizeof(frames->header) - frames->header_size);
    if (count <= 0)
        return count < 0 && would_retry() ? 0 : -1;
    frames->header_size += (size_t)count;
    if (frames->header_size == sizeof(frames->header)) {
        frames->remaining = ntohl(frames->header);
        if (frames->remaining > BUFFER_BYTES || frames->remaining > EXCHANGE_BYTES - frames->total)
            return -1;
        frames->header_size = 0;
        frames->total += frames->remaining;
        frames->ended = frames->remaining == 0;
    }
    return 0;
}

static int receive_response(int socket_fd, struct buffer *response, size_t *total)
{
    const ssize_t count = read(socket_fd, response->bytes + sizeof(uint32_t), BUFFER_BYTES);
    if (count < 0)
        return would_retry() ? 0 : -1;
    if ((size_t)count > EXCHANGE_BYTES - *total)
        return -1;
    *total += (size_t)count;
    const uint32_t header = htonl((uint32_t)count);
    memcpy(response->bytes, &header, sizeof(header));
    response->offset = 0;
    response->size = sizeof(header) + (size_t)count;
    response->eof = count == 0;
    return 0;
}

static int relay_framed(int socket_fd, long long deadline)
{
    struct request_frames frames = {0};
    struct buffer request = {0};
    struct buffer response = {0};
    size_t response_total = 0;
    bool app_writes = true;

    while (!frames.ended || !response.eof || response.size) {
        if (response.eof) {
            request.size = 0;
            app_writes = false;
        }
        if (frames.ended && !request.size && app_writes) {
            (void)shutdown(socket_fd, SHUT_WR);
            app_writes = false;
        }

        const short receive = !response.eof && !response.size ? POLLIN : 0;
        const short send = app_writes && request.size ? POLLOUT : 0;
        struct pollfd fds[] = {
            {.fd = !frames.ended && !request.size ? STDIN_FILENO : -1, .events = POLLIN},
            {.fd = receive || send ? socket_fd : -1, .events = receive | send},
            {.fd = response.size ? STDOUT_FILENO : -1, .events = POLLOUT},
        };
        if (wait_ready(fds, sizeof(fds) / sizeof(fds[0]), deadline) < 0)
            return -1;
        if (fds[0].revents & (POLLERR | POLLNVAL) || fds[1].revents & POLLNVAL ||
            fds[2].revents & (POLLERR | POLLHUP | POLLNVAL))
            return -1;
        if (fds[2].revents & POLLOUT && flush(STDOUT_FILENO, &response) < 0)
            return -1;
        if (fds[0].revents & (POLLIN | POLLHUP)) {
            if (receive_request(&frames, &request) < 0)
                return -1;
            if (!app_writes)
                request.size = 0;
        }
        if (receive && (fds[1].revents & (POLLIN | POLLHUP | POLLERR)) &&
            receive_response(socket_fd, &response, &response_total) < 0)
            return -1;
        if (send && (fds[1].revents & (POLLOUT | POLLHUP | POLLERR)) &&
            flush(socket_fd, &request) < 0) {
            /* Finish reading the app response and drain the host's bounded request frames. */
            request.size = 0;
            app_writes = false;
        }
    }
    return 0;
}

static int relay_connection(int (*transfer)(int, long long))
{
    const long long start = monotonic_milliseconds();
    if (start < 0)
        return -1;
    const int socket_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (socket_fd < 0)
        return -1;
    const long long deadline = start + TIMEOUT_MILLISECONDS;
    const bool succeeded = set_nonblocking(socket_fd) == 0 &&
        connect_loopback(socket_fd, deadline) == 0 && transfer(socket_fd, deadline) == 0;
    (void)close(socket_fd);
    return succeeded ? 0 : -1;
}

static int serve_framed(void)
{
    for (;;) {
        struct pollfd input = {.fd = STDIN_FILENO, .events = POLLIN};
        const long long start = monotonic_milliseconds();
        if (start < 0 || wait_ready(&input, 1, start + IDLE_MILLISECONDS) < 0)
            return EXIT_FAILURE;
        if (!(input.revents & POLLIN))
            return (input.revents & POLLHUP) ? EXIT_SUCCESS : EXIT_FAILURE;
        if (relay_connection(relay_framed) < 0)
            return EXIT_FAILURE;
    }
}

int main(int argc, char **argv)
{
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR ||
        set_nonblocking(STDIN_FILENO) < 0 || set_nonblocking(STDOUT_FILENO) < 0)
        return EXIT_FAILURE;
    if (argc == 2 && strcmp(argv[1], "--stdio") == 0)
        return serve_framed();
    const bool succeeded = argc == 1 && relay_connection(relay) == 0;
    return succeeded ? EXIT_SUCCESS : EXIT_FAILURE;
}
