/* lecture_capture.c: the recording core of the lecture-note device, in one C program.
 *
 * It owns the button and LED (WiringPi, BCM numbering), the microphone (ALSA) and the
 * camera (a continuous rpicam-vid MJPEG stream), and writes a lecture's files itself:
 *   DATA/<sid>/audio/000001.wav + 000001.time.json   ten-second segments, silence marked
 *   DATA/<sid>/photos/000001.jpg + 000001.time.json  one camera frame every interval
 *   DATA/<sid>/capture-state.json                    recording / done, with times and counts
 * Every file appears by rename, so a reader never sees half of one.
 *
 * Whether a lecture is being recorded is one variable, is_running, and only this program
 * changes it: the button flips it at once, and the web application (Python) can only ask, with
 * START and STOP. Python follows the STARTED and STOPPED events and never decides by itself, so
 * the two sides cannot disagree, and recording never depends on the Python side being alive.
 * While the web page records from a browser, the application locks the button (LOCK 1); the
 * lock lapses when the application stops pinging, so a crash cannot leave the button dead.
 *
 * usage: lecture-capture --data DIR [--mock] [--cmd-queue /NAME --event-queue /NAME]
 *   Every copy takes DATA/.capture.lock, so only one runs per data folder. Without queue names
 *   it creates /lecture-capture-cmd and /lecture-capture-evt itself and keeps running when clients come and go (the
 *   systemd service). With names (queues made by the client) it is the client's child and stops
 *   when the client dies. --mock skips WiringPi; the PRESS command then stands in for the button.
 *
 * Commands: PING, START <sid> <interval>, STOP, LED 0|1, LOCK 0|1, PRESS (mock), QUIT
 * Events:   READY, PONG idle|recording <sid>, STARTED <sid> <interval> <button 0|1>,
 *           REFUSED <sid> <reason>, BUTTON_LOCKED, LOCK 0|1,
 *           STOPPED <sid> <segments> <photos>, RECORDING <device>, LEVEL <percent>,
 *           OVERRUN <count>, SEGMENT <index> <frames> <start> <speech 0|1>, AUDIO_ERROR <text>,
 *           PHOTO <index> <start>, CAMERA_ERROR <text>, LED 0|1, GPIO_ERROR <text>,
 *           WARN <text>, ERROR <text>
 * Sending never blocks: when the event queue is full the oldest event is dropped, so a client
 * that stopped reading can never stall the microphone or the camera.
 *
 * Environment: CAPTURE_QUEUE_PREFIX (lecture-capture), LED_PIN (17), BUTTON_PIN (27), AUDIO_DEVICE (otherwise "default" and then every
 * device /proc/asound lists for capture), CAMERA_COMMAND (a shell command writing MJPEG to
 * stdout, instead of rpicam-vid), CAMERA_WARMUP_MS (1000), VAD=0 / VAD_MIN_RMS / VAD_RATIO (silence detection).
 */
#define _GNU_SOURCE
#include <alsa/asoundlib.h>
#include <wiringPi.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <mqueue.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MSG_SIZE 256
#define SID_MAX 64
#define RATE 16000
#define SEGMENT_SECONDS 10
#define CLIENT_TIMEOUT_MS 6000
#define CAMERA_WARMUP_MS 1000   /* frames before this are dropped while exposure settles */
#define FRAME_MAX (16u << 20)

static volatile sig_atomic_t running = 1;
static void on_signal(int signal_number) { (void)signal_number; running = 0; }

static uint64_t monotonic_ms(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000u + (uint64_t)now.tv_nsec / 1000000u;
}

/* ---------- events ---------- */

static mqd_t events = (mqd_t)-1;
static pthread_mutex_t emit_lock = PTHREAD_MUTEX_INITIALIZER;

static void emit(const char *format, ...) {
    char message[MSG_SIZE];
    va_list args;
    va_start(args, format);
    int n = vsnprintf(message, sizeof message, format, args);
    va_end(args);
    if (n < 0) return;
    size_t length = (size_t)n < sizeof message ? (size_t)n : sizeof message - 1;
    if (events == (mqd_t)-1) { fprintf(stderr, "%s\n", message); return; }
    pthread_mutex_lock(&emit_lock);
    for (int attempt = 0; attempt < 3; attempt++) {
        if (mq_send(events, message, length, 0) == 0) break;
        if (errno != EAGAIN) { fprintf(stderr, "event dropped (%s): %s\n", strerror(errno), message); break; }
        char old[8192];
        if (mq_receive(events, old, sizeof old, NULL) < 0 && errno != EAGAIN) break;  /* drop the oldest */
    }
    pthread_mutex_unlock(&emit_lock);
}

/* ---------- small file helpers ---------- */

static int write_file(const char *path, const void *head, size_t head_length, const void *body, size_t body_length) {
    FILE *file = fopen(path, "wb");
    if (!file) return -1;
    bool ok = fwrite(head, 1, head_length, file) == head_length
        && (body_length == 0 || fwrite(body, 1, body_length, file) == body_length)
        && fflush(file) == 0 && fsync(fileno(file)) == 0;
    int saved = errno;
    if (fclose(file) != 0 && ok) return -1;
    if (!ok) { errno = saved; return -1; }
    return 0;
}

/* Write text to path through path.tmp and a rename. */
static int publish_text(const char *path, const char *text) {
    char temp[PATH_MAX];
    if (snprintf(temp, sizeof temp, "%s.tmp", path) >= (int)sizeof temp) { errno = ENAMETOOLONG; return -1; }
    if (write_file(temp, text, strlen(text), NULL, 0) || rename(temp, path)) {
        int saved = errno; unlink(temp); errno = saved; return -1;
    }
    return 0;
}

static bool join_path(char *out, const char *a, const char *b) {
    return snprintf(out, PATH_MAX, "%s/%s", a, b) < PATH_MAX;
}

/* Highest NNNNNN number among files ending in suffix in dir, so numbering continues after a restart. */
static unsigned long last_index(const char *dir, const char *suffix) {
    unsigned long best = 0;
    DIR *folder = opendir(dir);
    if (!folder) return 0;
    size_t suffix_length = strlen(suffix);
    for (struct dirent *entry; (entry = readdir(folder));) {
        size_t length = strlen(entry->d_name);
        if (length != 6 + suffix_length || strcmp(entry->d_name + 6, suffix)) continue;
        char *end = NULL;
        unsigned long value = strtoul(entry->d_name, &end, 10);
        if (end == entry->d_name + 6 && value > best) best = value;
    }
    closedir(folder);
    return best;
}

static void iso_now(char *out, size_t size) {
    time_t now = time(NULL);
    struct tm local;
    localtime_r(&now, &local);
    char zone[8];
    strftime(zone, sizeof zone, "%z", &local);   /* +0900 -> +09:00 */
    size_t n = strftime(out, size, "%Y-%m-%dT%H:%M:%S", &local);
    if (n && strlen(zone) == 5) snprintf(out + n, size - n, "%.3s:%s", zone, zone + 3);
}

/* ---------- audio: ten-second WAV segments with silence detection ----------
 * The room's noise floor is the quietest half second of the last 30 seconds: a speaker pauses
 * within that, and a steady fan or hum sets it at once. A 20 ms frame three times louder than
 * the floor (and above an absolute minimum) counts as voiced; a segment with less than 5% of
 * its frames voiced is marked "speech": false in its .time.json, so transcription can skip it.
 * Whisper is slow on the Pi and invents words in silence. A single spoken sentence is enough
 * to keep a segment. */
#define FLOOR_BLOCKS 60      /* half-second blocks remembered: 30 seconds */
#define BLOCK_FRAMES 25      /* 20 ms frames in half a second */

typedef struct {
    const char *dir;
    unsigned long index, published;
    double start_seconds;
    uint64_t frames_written;
    int16_t samples[RATE * SEGMENT_SECONDS];
    unsigned char bytes[RATE * SEGMENT_SECONDS * 2];
    size_t used;
    bool vad;
    double min_rms, ratio, frame_square, block_sum;
    double blocks[FLOOR_BLOCKS];   /* mean frame level of recent half seconds, a ring */
    size_t frame_used, block_frames, block_count, block_next;
    unsigned long frames, voiced;
} Segments;

static void put16(unsigned char *p, uint16_t v) { p[0] = (unsigned char)(v & 0xff); p[1] = (unsigned char)(v >> 8); }
static void put32(unsigned char *p, uint32_t v) { for (int i = 0; i < 4; i++) p[i] = (unsigned char)((v >> (8 * i)) & 0xff); }

static void close_frame(Segments *s) {
    if (s->frame_used == 0) return;
    double rms = sqrt(s->frame_square / (double)s->frame_used);
    double floor = rms;   /* nothing heard yet: this frame is the floor, so not voiced */
    for (size_t i = 0; i < s->block_count; i++)
        if (i == 0 || s->blocks[i] < floor) floor = s->blocks[i];
    double threshold = floor * 3.0 > s->min_rms ? floor * 3.0 : s->min_rms;
    s->frames++;
    if (rms > threshold) s->voiced++;
    s->block_sum += rms;
    if (++s->block_frames == BLOCK_FRAMES) {
        s->blocks[s->block_next] = s->block_sum / BLOCK_FRAMES;
        s->block_next = (s->block_next + 1) % FLOOR_BLOCKS;
        if (s->block_count < FLOOR_BLOCKS) s->block_count++;
        s->block_sum = 0;
        s->block_frames = 0;
    }
    s->frame_square = 0;
    s->frame_used = 0;
}

static void add_sample(Segments *s, int16_t value) {
    s->samples[s->used++] = value;
    s->frame_square += (double)value * value;
    if (++s->frame_used == RATE / 50) close_frame(s);
}

/* Publish buffered samples as the next segment. Returns 0 on success, -1 with errno set. */
static int publish_segment(Segments *s) {
    if (s->used == 0) return 0;
    unsigned long index = s->index + 1;
    char name[32], part[PATH_MAX], wav[PATH_MAX], info[PATH_MAX];
    snprintf(name, sizeof name, "%06lu.part", index);
    if (!join_path(part, s->dir, name)) { errno = ENAMETOOLONG; return -1; }
    snprintf(name, sizeof name, "%06lu.wav", index);
    if (!join_path(wav, s->dir, name)) { errno = ENAMETOOLONG; return -1; }
    snprintf(name, sizeof name, "%06lu.time.json", index);
    if (!join_path(info, s->dir, name)) { errno = ENAMETOOLONG; return -1; }

    uint32_t data_bytes = (uint32_t)(s->used * 2);
    unsigned char header[44];
    memcpy(header, "RIFF", 4); put32(header + 4, 36 + data_bytes); memcpy(header + 8, "WAVE", 4);
    memcpy(header + 12, "fmt ", 4); put32(header + 16, 16); put16(header + 20, 1); put16(header + 22, 1);
    put32(header + 24, RATE); put32(header + 28, RATE * 2); put16(header + 32, 2); put16(header + 34, 16);
    memcpy(header + 36, "data", 4); put32(header + 40, data_bytes);
    for (size_t i = 0; i < s->used; i++) put16(s->bytes + 2 * i, (uint16_t)s->samples[i]);

    close_frame(s);
    bool speech = !s->vad || s->frames == 0 || (double)s->voiced >= s->ratio * (double)s->frames;
    double start = s->start_seconds + (double)s->frames_written / RATE;
    char json[160];
    snprintf(json, sizeof json, "{\"start\": %.3f, \"duration\": %.3f, \"speech\": %s, \"voiced\": %.3f}", start,
             (double)s->used / RATE, speech ? "true" : "false", s->frames ? (double)s->voiced / (double)s->frames : 0.0);

    /* Timing first, audio last: a visible .wav always has its timing file. */
    if (publish_text(info, json)) return -1;
    if (write_file(part, header, sizeof header, s->bytes, data_bytes) || rename(part, wav)) {
        int saved = errno; unlink(part); unlink(info); errno = saved; return -1;
    }
    emit("SEGMENT %lu %zu %.3f %d", index, s->used, start, speech ? 1 : 0);
    s->frames = s->voiced = 0;
    s->index = index;
    s->published++;
    s->frames_written += s->used;
    s->used = 0;
    return 0;
}

static double env_double(const char *name, double fallback, double min, double max) {
    const char *text = getenv(name);
    char *end = NULL;
    if (!text || !*text) return fallback;
    double value = strtod(text, &end);
    return end != text && !*end && isfinite(value) && value >= min && value <= max ? value : fallback;
}

/* Devices to try: AUDIO_DEVICE alone when set; otherwise "default", then every capture device
 * /proc/asound lists (as plughw, which converts to 16 kHz mono itself). On the Pi 5 "default"
 * is often the HDMI output, which cannot record. */
static int device_candidates(char list[][96], int max) {
    const char *configured = getenv("AUDIO_DEVICE");
    if (configured && *configured) { snprintf(list[0], 96, "%s", configured); return 1; }
    int count = 0;
    snprintf(list[count++], 96, "default");
    char ids[32][32] = {{0}};
    FILE *cards = fopen("/proc/asound/cards", "r");
    char line[256];
    while (cards && fgets(line, sizeof line, cards)) {
        int card; char id[32];
        if (sscanf(line, " %d [%31[^] ]", &card, id) == 2 && card >= 0 && card < 32) snprintf(ids[card], 32, "%s", id);
    }
    if (cards) fclose(cards);
    FILE *pcm = fopen("/proc/asound/pcm", "r");
    while (pcm && count < max && fgets(line, sizeof line, pcm)) {
        int card, device;
        if (sscanf(line, "%d-%d:", &card, &device) != 2 || !strstr(line, "capture") || card < 0 || card >= 32) continue;
        if (ids[card][0]) snprintf(list[count++], 96, "plughw:CARD=%s,DEV=%d", ids[card], device);
        else snprintf(list[count++], 96, "plughw:%d,%d", card, device);
    }
    if (pcm) fclose(pcm);
    return count;
}

typedef struct {
    pthread_t thread;
    bool started;
    char dir[PATH_MAX];
    uint64_t t0;              /* monotonic ms of the lecture's start */
    unsigned long published;  /* segments written in this lecture */
    bool client;              /* LEVEL only goes out while a client listens */
} Audio;

/* Shared with the recording thread, so atomic: is_running is the recording state, set only by
 * start_lecture and stop_lecture on the main thread; client_alive says a client pings. */
static atomic_bool is_running = false, client_alive = false;

static void wait_while_running(int ms) {
    for (int waited = 0; waited < ms && atomic_load(&is_running) && running; waited += 100) usleep(100000);
}

/* Record from one device until stopped or it fails. Returns 0 when stopped, 1 when the device
 * could not be opened (try the next one), 2 when capture failed after it started. */
static int record_device(Audio *audio, Segments *segments, const char *device, int16_t *chunk) {
    snd_pcm_t *pcm = NULL;
    int err = snd_pcm_open(&pcm, device, SND_PCM_STREAM_CAPTURE, 0);
    if (err < 0) { emit("AUDIO_ERROR cannot open %s: %s", device, snd_strerror(err)); return 1; }
    err = snd_pcm_set_params(pcm, SND_PCM_FORMAT_S16_LE, SND_PCM_ACCESS_RW_INTERLEAVED, 1, RATE, 1, 500000);
    if (err < 0) {
        emit("AUDIO_ERROR cannot configure %s for 16 kHz mono: %s", device, snd_strerror(err));
        snd_pcm_close(pcm);
        return 1;
    }
    segments->index = last_index(audio->dir, ".wav");
    segments->start_seconds = (double)(monotonic_ms() - audio->t0) / 1000.0;
    segments->frames_written = 0;
    bool capturing = false;
    unsigned long overruns = 0, level_frames = 0;
    int peak = 0, rc = 0;
    while (atomic_load(&is_running) && running) {
        snd_pcm_sframes_t n = snd_pcm_readi(pcm, chunk, RATE / 10);   /* 100 ms per read keeps STOP quick */
        if (n < 0) {
            if (n == -EPIPE) emit("OVERRUN %lu", ++overruns);
            err = snd_pcm_recover(pcm, (int)n, 1);
            if (err < 0) { emit("AUDIO_ERROR capture failed on %s: %s", device, snd_strerror(err)); rc = 2; break; }
            continue;
        }
        if (n > 0 && !capturing) { capturing = true; emit("RECORDING %s", device); }
        for (snd_pcm_sframes_t i = 0; i < n; i++) {
            int value = chunk[i], magnitude = value < 0 ? -value : value;
            if (magnitude > peak) peak = magnitude;
            add_sample(segments, chunk[i]);
            if (segments->used == RATE * SEGMENT_SECONDS && publish_segment(segments)) {
                emit("AUDIO_ERROR cannot write a segment in %s: %s", audio->dir, strerror(errno));
                segments->used = 0;
                rc = 2;
                break;
            }
        }
        if (rc) break;
        level_frames += (unsigned long)n;
        if (level_frames >= RATE) {
            if (atomic_load(&client_alive)) emit("LEVEL %d", peak * 100 / 32768);
            peak = 0;
            level_frames = 0;
        }
    }
    /* Keep whatever was captured, including after a capture error. */
    if (publish_segment(segments)) emit("AUDIO_ERROR cannot write a segment in %s: %s", audio->dir, strerror(errno));
    snd_pcm_close(pcm);
    return rc;
}

static void *audio_main(void *argument) {
    Audio *audio = argument;
    Segments *segments = calloc(1, sizeof *segments);
    int16_t *chunk = malloc(RATE / 10 * sizeof *chunk);
    if (!segments || !chunk) { emit("AUDIO_ERROR out of memory"); free(segments); free(chunk); return NULL; }
    segments->dir = audio->dir;
    segments->vad = !(getenv("VAD") && !strcmp(getenv("VAD"), "0"));
    segments->min_rms = env_double("VAD_MIN_RMS", 200, 0, 32767);
    segments->ratio = env_double("VAD_RATIO", 0.05, 0, 1);
    while (atomic_load(&is_running) && running) {
        char devices[16][96];
        int count = device_candidates(devices, 16), result = 1;
        for (int i = 0; i < count && result == 1 && atomic_load(&is_running); i++)
            result = record_device(audio, segments, devices[i], chunk);
        audio->published += segments->published;
        segments->published = 0;
        if (!atomic_load(&is_running) || !running) break;
        if (result == 1) emit("AUDIO_ERROR no device can record; check that the USB microphone is plugged in (arecord -l)");
        wait_while_running(5000);   /* then look again: a microphone may have been plugged in */
    }
    free(segments);
    free(chunk);
    return NULL;
}

/* ---------- camera: one frame of a continuous MJPEG stream every interval ---------- */

typedef struct {
    pid_t pid;
    int fd;
    unsigned char *buffer;
    size_t used, capacity;
    unsigned char *frame;          /* the newest complete frame */
    size_t frame_length;
    uint64_t frame_at, first_frame_at, next_photo_at, retry_at;
    bool fresh;                    /* a frame arrived since the last photo */
    unsigned long index, saved;
    char dir[PATH_MAX], log[PATH_MAX];
} Camera;

/* Length of the complete JPEG at the start of data, 0 when more bytes are needed, or -1 when the
 * data does not start with a well-formed JPEG. Walks the markers, so an FF D9 inside a header
 * segment cannot end a frame early; inside entropy-coded data FF is always followed by 00 or a
 * restart marker. */
static long jpeg_length(const unsigned char *data, size_t length) {
    if (length < 4) return 0;
    if (data[0] != 0xFF || data[1] != 0xD8) return -1;
    size_t i = 2;
    while (i + 4 <= length) {
        if (data[i] != 0xFF) return -1;
        unsigned char marker = data[i + 1];
        if (marker == 0xFF) { i++; continue; }
        if (marker == 0xD9) return (long)(i + 2);
        if ((marker >= 0xD0 && marker <= 0xD7) || marker == 0x01) { i += 2; continue; }
        size_t segment = (size_t)data[i + 2] << 8 | data[i + 3];
        if (segment < 2) return -1;
        i += 2 + segment;
        if (marker == 0xDA) {
            while (i + 1 < length && !(data[i] == 0xFF && data[i + 1] != 0x00 && !(data[i + 1] >= 0xD0 && data[i + 1] <= 0xD7))) i++;
            if (i + 1 >= length) return 0;
        }
    }
    return 0;
}

static void camera_stop(Camera *camera) {
    if (camera->pid > 0) {
        kill(-camera->pid, SIGTERM);   /* its process group: a CAMERA_COMMAND shell and what it runs */
        for (int i = 0; i < 30 && waitpid(camera->pid, NULL, WNOHANG) == 0; i++) usleep(100000);
        if (waitpid(camera->pid, NULL, WNOHANG) == 0) { kill(-camera->pid, SIGKILL); waitpid(camera->pid, NULL, 0); }
    }
    if (camera->fd >= 0) close(camera->fd);
    camera->pid = -1;
    camera->fd = -1;
    camera->used = 0;
}

static void camera_start(Camera *camera) {
    int pipe_fds[2];
    if (pipe2(pipe_fds, O_CLOEXEC)) { emit("CAMERA_ERROR pipe: %s", strerror(errno)); return; }
    pid_t pid = fork();
    if (pid < 0) {
        emit("CAMERA_ERROR fork: %s", strerror(errno));
        close(pipe_fds[0]); close(pipe_fds[1]);
        return;
    }
    if (pid == 0) {
        prctl(PR_SET_PDEATHSIG, SIGTERM);
        setpgid(0, 0);
        dup2(pipe_fds[1], STDOUT_FILENO);
        int log = open(camera->log, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
        if (log >= 0) dup2(log, STDERR_FILENO);
        int null = open("/dev/null", O_RDONLY);
        if (null >= 0) dup2(null, STDIN_FILENO);
        const char *command = getenv("CAMERA_COMMAND");
        if (command && *command) execl("/bin/sh", "sh", "-c", command, (char *)NULL);
        else execlp("rpicam-vid", "rpicam-vid", "-t", "0", "-n", "--codec", "mjpeg", "--framerate", "2",
                    "--width", "2304", "--height", "1296", "-q", "90", "--flush", "-o", "-", (char *)NULL);
        fprintf(stderr, "cannot run the camera program: %s\n", strerror(errno));
        _exit(127);
    }
    close(pipe_fds[1]);
    fcntl(pipe_fds[0], F_SETFL, O_NONBLOCK);
    camera->pid = pid;
    camera->fd = pipe_fds[0];
    camera->used = 0;
    camera->first_frame_at = 0;
}

static void camera_failed(Camera *camera, int status) {
    char detail[160] = "";
    FILE *log = fopen(camera->log, "r");
    if (log) {   /* the last non-empty line of its error output says most */
        char line[512];
        while (fgets(line, sizeof line, log)) {
            line[strcspn(line, "\r\n")] = '\0';
            if (*line) snprintf(detail, sizeof detail, "%.159s", line);
        }
        fclose(log);
    }
    if (camera->fd >= 0) close(camera->fd);
    camera->fd = -1;
    camera->pid = -1;
    emit("CAMERA_ERROR camera stopped (%s %d)%s%s", WIFEXITED(status) ? "exit" : "signal",
         WIFEXITED(status) ? WEXITSTATUS(status) : WTERMSIG(status), *detail ? ": " : "", detail);
    camera->retry_at = monotonic_ms() + 5000;
}

static void save_photo(Camera *camera, uint64_t t0) {
    unsigned long index = camera->index + 1;
    char name[32], jpg[PATH_MAX], temp[PATH_MAX], info[PATH_MAX], json[64];
    snprintf(name, sizeof name, "%06lu.jpg", index);
    if (!join_path(jpg, camera->dir, name)) return;
    snprintf(name, sizeof name, "%06lu.tmp.jpg", index);
    if (!join_path(temp, camera->dir, name)) return;
    snprintf(name, sizeof name, "%06lu.time.json", index);
    if (!join_path(info, camera->dir, name)) return;
    double start = (double)(camera->frame_at - t0) / 1000.0;
    snprintf(json, sizeof json, "{\"start\": %.3f}", start < 0 ? 0 : start);
    if (write_file(temp, camera->frame, camera->frame_length, NULL, 0) || publish_text(info, json) || rename(temp, jpg)) {
        emit("CAMERA_ERROR cannot save a photo in %s: %s", camera->dir, strerror(errno));
        unlink(temp);
        return;
    }
    camera->index = index;
    camera->saved++;
    camera->fresh = false;
    emit("PHOTO %lu %.3f", index, start);
}

/* Read what the camera sent; keep the newest complete frame; save one when the interval is up. */
static void camera_poll(Camera *camera, uint64_t t0, unsigned interval_ms) {
    uint64_t now = monotonic_ms();
    if (camera->pid < 0) {
        if (now >= camera->retry_at) camera_start(camera);
        return;
    }
    for (;;) {
        if (camera->capacity - camera->used < 65536) {
            size_t capacity = camera->capacity ? camera->capacity * 2 : 1u << 20;
            if (capacity > FRAME_MAX) { camera->used = 0; capacity = camera->capacity; }   /* garbage: start over */
            unsigned char *grown = capacity != camera->capacity ? realloc(camera->buffer, capacity) : camera->buffer;
            if (!grown) { camera->used = 0; break; }
            camera->buffer = grown;
            camera->capacity = capacity;
        }
        ssize_t n = read(camera->fd, camera->buffer + camera->used, camera->capacity - camera->used);
        if (n > 0) { camera->used += (size_t)n; continue; }
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) break;
        int status = 0;   /* end of stream: the camera program exited */
        waitpid(camera->pid, &status, 0);
        camera_failed(camera, status);
        return;
    }
    for (;;) {
        long length = jpeg_length(camera->buffer, camera->used);
        if (length == 0) break;
        if (length > 0) {
            if (!camera->first_frame_at) camera->first_frame_at = now;
            if (now - camera->first_frame_at >= (uint64_t)env_double("CAMERA_WARMUP_MS", CAMERA_WARMUP_MS, 0, 60000)) {
                unsigned char *frame = realloc(camera->frame, (size_t)length);
                if (frame) {
                    memcpy(frame, camera->buffer, (size_t)length);
                    camera->frame = frame;
                    camera->frame_length = (size_t)length;
                    camera->frame_at = now;
                    camera->fresh = true;
                }
            }
        } else {   /* not a frame start: skip to the next FF D8 */
            unsigned char *next = memmem(camera->buffer + 1, camera->used - 1, "\xFF\xD8", 2);
            length = next ? next - camera->buffer : (long)camera->used;
        }
        memmove(camera->buffer, camera->buffer + length, camera->used - (size_t)length);
        camera->used -= (size_t)length;
    }
    if (camera->fresh && now >= camera->next_photo_at) {
        save_photo(camera, t0);
        camera->next_photo_at = (camera->next_photo_at + interval_ms > now ? camera->next_photo_at : now) + interval_ms;
    }
}

/* ---------- the lecture being recorded ---------- */

static const char *data_dir;
static char sid[SID_MAX] = "";
static char started_at[40];
static unsigned interval = 10;
static uint64_t t0;
static Audio audio;
static Camera camera = { .pid = -1, .fd = -1 };

static bool valid_sid(const char *text) {
    size_t length = strlen(text);
    if (length == 0 || length >= SID_MAX || text[0] == '.') return false;
    for (const char *c = text; *c; c++)
        if (!(*c >= '0' && *c <= '9') && !(*c >= 'a' && *c <= 'z') && !(*c >= 'A' && *c <= 'Z') && *c != '_' && *c != '-') return false;
    return true;
}

static void write_state(const char *state, unsigned long segments, unsigned long photos) {
    char path[PATH_MAX], ended[40] = "", json[384];
    if (snprintf(path, sizeof path, "%s/%s/capture-state.json", data_dir, sid) >= (int)sizeof path) return;
    if (!strcmp(state, "done")) iso_now(ended, sizeof ended);
    snprintf(json, sizeof json, "{\"state\": \"%s\", \"started\": \"%s\", \"ended\": %s%s%s, \"segments\": %lu, \"photos\": %lu}",
             state, started_at, *ended ? "\"" : "", *ended ? ended : "null", *ended ? "\"" : "", segments, photos);
    if (publish_text(path, json)) emit("WARN cannot write %s: %s", path, strerror(errno));
}

/* The photo interval the application last saved, for a lecture started by the button alone. */
static unsigned saved_interval(void) {
    char path[PATH_MAX], text[8192];
    if (!join_path(path, data_dir, "settings.json")) return 10;
    FILE *file = fopen(path, "r");
    if (!file) return 10;
    size_t n = fread(text, 1, sizeof text - 1, file);
    fclose(file);
    text[n] = '\0';
    char *key = strstr(text, "\"photo_interval\"");
    char *colon = key ? strchr(key, ':') : NULL;
    long value = colon ? strtol(colon + 1, NULL, 10) : 0;
    return value >= 5 && value <= 300 ? (unsigned)value : 10;
}

static bool start_lecture(const char *id, unsigned seconds, bool by_button) {
    char folder[PATH_MAX];
    if (snprintf(folder, sizeof folder, "%s/%s", data_dir, id) >= (int)sizeof folder
        || (mkdir(folder, 0755) && errno != EEXIST)) {
        emit("ERROR cannot create %s: %s", folder, strerror(errno));
        return false;
    }
    snprintf(sid, sizeof sid, "%s", id);
    interval = seconds;
    iso_now(started_at, sizeof started_at);
    if (!join_path(audio.dir, folder, "audio") || !join_path(camera.dir, folder, "photos") || !join_path(camera.log, folder, "camera.log")) {
        emit("ERROR path too long: %s", folder);
        return false;
    }
    mkdir(audio.dir, 0755);
    mkdir(camera.dir, 0755);
    if (by_button) {
        char path[PATH_MAX], json[160];
        snprintf(json, sizeof json, "{\"photo_interval\": %u, \"source\": \"device\", \"trigger\": \"button\"}", seconds);
        if (join_path(path, folder, "capture.json")) publish_text(path, json);
    }
    write_state("recording", 0, 0);
    t0 = monotonic_ms();
    audio.t0 = t0;
    audio.published = 0;
    atomic_store(&is_running, true);   /* before the thread starts: it records while this holds */
    audio.started = pthread_create(&audio.thread, NULL, audio_main, &audio) == 0;
    if (!audio.started) emit("AUDIO_ERROR cannot start the recording thread");
    camera.index = last_index(camera.dir, ".jpg");
    camera.saved = 0;
    camera.fresh = false;
    camera.next_photo_at = 0;
    camera.retry_at = 0;
    camera_start(&camera);
    emit("STARTED %s %u %d", sid, interval, by_button ? 1 : 0);
    return true;
}

static void stop_lecture(void) {
    if (!atomic_load(&is_running)) return;
    atomic_store(&is_running, false);   /* the recording thread writes its last segment and ends */
    camera_stop(&camera);
    if (audio.started) pthread_join(audio.thread, NULL);
    audio.started = false;
    write_state("done", audio.published, camera.saved);
    emit("STOPPED %s %lu %lu", sid, audio.published, camera.saved);
}

static void new_sid(char *out, size_t size) {
    unsigned char random[4] = {0};
    int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
    if (fd >= 0) { if (read(fd, random, sizeof random) != (ssize_t)sizeof random) memset(random, 0, sizeof random); close(fd); }
    time_t now = time(NULL);
    struct tm local;
    localtime_r(&now, &local);
    size_t n = strftime(out, size, "%Y%m%d_%H%M%S_", &local);
    snprintf(out + n, size - n, "%02x%02x%02x%02x", random[0], random[1], random[2], random[3]);
}

/* ---------- button and LED ---------- */

static bool gpio_ready = false, led_requested = false, led_shown = false, button_locked = false;
static int led_pin = -1, button_pin = -1;

static void update_led(void) {
    bool on = atomic_load(&is_running) || led_requested;
    if (gpio_ready && on != led_shown) digitalWrite(led_pin, on ? HIGH : LOW);
    led_shown = on;
}

static int parse_pin(const char *name, int fallback) {
    const char *value = getenv(name);
    char *end = NULL;
    if (!value || !*value) return fallback;
    long n = strtol(value, &end, 10);
    return end != value && !*end && n >= 0 && n <= 27 ? (int)n : -1;
}

static void gpio_setup(char *error, size_t size) {
    led_pin = parse_pin("LED_PIN", 17);
    button_pin = parse_pin("BUTTON_PIN", 27);
    if (led_pin < 0 || button_pin < 0) snprintf(error, size, "LED_PIN and BUTTON_PIN must be BCM numbers 0-27");
    else if (led_pin == button_pin) snprintf(error, size, "LED_PIN and BUTTON_PIN must differ");
    else if (wiringPiSetupGpio() < 0) snprintf(error, size, "WiringPi initialization failed; check GPIO permissions and Pi 5 support");
    else {
        pinMode(led_pin, OUTPUT);
        digitalWrite(led_pin, LOW);
        pinMode(button_pin, INPUT);
        pullUpDnControl(button_pin, PUD_UP);
        gpio_ready = true;
    }
}

/* The button decides here, whether or not the application listens. */
static void pressed(void) {
    if (button_locked && atomic_load(&client_alive)) { emit("BUTTON_LOCKED"); return; }
    if (atomic_load(&is_running)) stop_lecture();
    else {
        char id[SID_MAX];
        new_sid(id, sizeof id);
        start_lecture(id, saved_interval(), true);
    }
    update_led();
}

/* ---------- commands ---------- */

static uint64_t last_ping = 0;

static void handle(char *command, bool mock) {
    command[strcspn(command, "\r\n")] = '\0';
    if (!strcmp(command, "PING")) {
        last_ping = monotonic_ms();
        atomic_store(&client_alive, true);
        if (atomic_load(&is_running)) emit("PONG recording %s", sid);
        else emit("PONG idle");
    } else if (!strncmp(command, "START ", 6)) {
        char id[SID_MAX + 1];
        unsigned seconds = 0;
        if (sscanf(command + 6, "%64s %u", id, &seconds) != 2 || !valid_sid(id) || seconds < 5 || seconds > 300)
            emit("ERROR invalid START");
        else if (atomic_load(&is_running)) emit("REFUSED %s already recording %s", id, sid);
        else start_lecture(id, seconds, false);
    } else if (!strcmp(command, "STOP")) {
        if (atomic_load(&is_running)) stop_lecture();
        else emit("WARN not recording");
    } else if (!strcmp(command, "LED 1") || !strcmp(command, "LED 0")) {
        led_requested = command[4] == '1';
        emit("LED %d", led_requested ? 1 : 0);
    } else if (!strcmp(command, "LOCK 1") || !strcmp(command, "LOCK 0")) {
        button_locked = command[5] == '1';
        emit("LOCK %d", button_locked ? 1 : 0);
    } else if (mock && !strcmp(command, "PRESS")) pressed();
    else if (!strcmp(command, "QUIT")) running = 0;
    else emit("WARN unknown command");
    update_led();
}

static int usage(void) {
    fprintf(stderr, "usage: lecture-capture --data DIR [--mock] [--cmd-queue /NAME --event-queue /NAME]\n");
    return 2;
}

int main(int argc, char **argv) {
    bool mock = false;
    const char *command_name = NULL, *event_name = NULL;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--mock")) mock = true;
        else if (!strcmp(argv[i], "--data") && i + 1 < argc) data_dir = argv[++i];
        else if (!strcmp(argv[i], "--cmd-queue") && i + 1 < argc) command_name = argv[++i];
        else if (!strcmp(argv[i], "--event-queue") && i + 1 < argc) event_name = argv[++i];
        else return usage();
    }
    if (!data_dir || !command_name != !event_name) return usage();
    bool own_queues = !command_name;

    struct sigaction action;
    memset(&action, 0, sizeof action);
    action.sa_handler = on_signal;   /* no SA_RESTART: a signal interrupts a blocking read */
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    signal(SIGPIPE, SIG_IGN);
    mkdir(data_dir, 0755);

    /* one copy per data folder, whether it is the service or a client's child: two would both
     * answer the button and fight over the camera */
    int lock = -1;
    char lock_path[PATH_MAX];
    if (!join_path(lock_path, data_dir, ".capture.lock") || (lock = open(lock_path, O_RDWR | O_CREAT | O_CLOEXEC, 0600)) < 0
        || flock(lock, LOCK_EX | LOCK_NB)) {
        fprintf(stderr, "lecture-capture is already running for %s (or %s cannot be locked)\n", data_dir, lock_path);
        return 1;
    }
    struct mq_attr attributes = { .mq_maxmsg = 10, .mq_msgsize = MSG_SIZE };
    if (own_queues) {
        static char own_command[128], own_event[128];   /* CAPTURE_QUEUE_PREFIX keeps a test copy apart */
        const char *prefix = getenv("CAPTURE_QUEUE_PREFIX");
        if (!prefix || !*prefix || strchr(prefix, '/') || strlen(prefix) > 100) prefix = "lecture-capture";
        snprintf(own_command, sizeof own_command, "/%s-cmd", prefix);
        snprintf(own_event, sizeof own_event, "/%s-evt", prefix);
        command_name = own_command;
        event_name = own_event;
        mq_unlink(command_name);   /* left over from a copy that was killed */
        mq_unlink(event_name);
        mode_t mask = umask(077);
        events = mq_open(event_name, O_RDWR | O_CREAT | O_NONBLOCK, 0600, &attributes);
        umask(mask);
    } else {
        prctl(PR_SET_PDEATHSIG, SIGTERM);   /* the client's child: stop with it */
        events = mq_open(event_name, O_RDWR | O_NONBLOCK);
    }
    if (events == (mqd_t)-1 || mq_getattr(events, &attributes) || attributes.mq_msgsize < MSG_SIZE) {
        fprintf(stderr, "cannot use event queue %s: %s\n", event_name, strerror(errno));
        return 1;
    }
    mode_t mask = umask(077);
    mqd_t commands = own_queues ? mq_open(command_name, O_RDONLY | O_CREAT | O_NONBLOCK, 0600, &attributes)
                                : mq_open(command_name, O_RDONLY | O_NONBLOCK);
    umask(mask);
    if (commands == (mqd_t)-1 || mq_getattr(commands, &attributes)) {
        emit("ERROR cannot open command queue %s: %s", command_name, strerror(errno));
        return 1;
    }
    char *buffer = malloc((size_t)attributes.mq_msgsize + 1);
    if (!buffer) { emit("ERROR out of memory"); return 1; }

    char gpio_error[160] = "";
    int stable = HIGH, candidate = HIGH;
    uint64_t changed_at = monotonic_ms();
    if (!mock) {
        gpio_setup(gpio_error, sizeof gpio_error);
        if (gpio_ready) stable = candidate = digitalRead(button_pin);
    }
    emit("READY");
    if (*gpio_error) emit("GPIO_ERROR %s", gpio_error);

    while (running) {
        struct pollfd inputs[2] = { { .fd = (int)commands, .events = POLLIN }, { .fd = atomic_load(&is_running) ? camera.fd : -1, .events = POLLIN } };
        int n = poll(inputs, 2, 10);
        if (n < 0 && errno != EINTR) { emit("ERROR poll: %s", strerror(errno)); break; }
        uint64_t now = monotonic_ms();
        bool alive = last_ping && now - last_ping < CLIENT_TIMEOUT_MS;
        if (atomic_load(&client_alive) && !alive) atomic_store(&client_alive, false);
        if (gpio_ready) {
            int current = digitalRead(button_pin);
            if (current != candidate) { candidate = current; changed_at = now; }
            if (candidate != stable && now - changed_at >= 50) {
                stable = candidate;
                if (stable == LOW) pressed();
            }
        }
        if (atomic_load(&is_running)) camera_poll(&camera, t0, interval * 1000u);
        if (n > 0 && (inputs[0].revents & POLLIN)) {
            ssize_t length;
            while (running && (length = mq_receive(commands, buffer, (size_t)attributes.mq_msgsize, NULL)) >= 0) {
                buffer[length] = '\0';
                handle(buffer, mock);
                if (!strcmp(buffer, "PING") && *gpio_error) emit("GPIO_ERROR %s", gpio_error);
            }
        }
    }
    stop_lecture();   /* keeps every file captured so far */
    led_requested = false;
    update_led();
    free(buffer);
    free(camera.buffer);
    free(camera.frame);
    mq_close(commands);
    mq_close(events);
    if (own_queues) { mq_unlink(command_name); mq_unlink(event_name); }
    if (lock >= 0) close(lock);
    return 0;
}
