#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

static void respond(int client) {
    char request[512] = {0};
    if (read(client, request, sizeof(request) - 1) < 1) return;

    if (strncmp(request, "POST / ", 7) == 0) {
        FILE *output = fopen("/data/value", "w");
        if (output == NULL) _exit(2);
        fputs("41", output);
        if (fclose(output) != 0) _exit(3);
    }
    int value = 0;
    FILE *input = fopen("/data/value", "r");
    if (input != NULL) {
        if (fscanf(input, "%d", &value) != 1) _exit(4);
        fclose(input);
    }
    char body[64];
    const int length = snprintf(body, sizeof(body), "revision=%d value=%d\n", REVISION, value);
    dprintf(client, "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
            "Connection: close\r\n\r\n%s", length, body);
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    const int listener = socket(AF_INET, SOCK_STREAM, 0);
    if (listener < 0) {
        perror("socket");
        return 1;
    }
    const int reuse = 1;
    if (setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse)) != 0) {
        perror("setsockopt");
        return 2;
    }
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(8080);
    if (bind(listener, (struct sockaddr *)&address, sizeof(address)) != 0 || listen(listener, 16) != 0) {
        perror("listen");
        return 3;
    }
    for (;;) {
        const int client = accept(listener, NULL, NULL);
        if (client >= 0) {
            respond(client);
            close(client);
        }
    }
}
