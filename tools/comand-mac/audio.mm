// The Cocoa controller posts work to one serial queue. URLSession delivers its
// callbacks there too. Only the PCM ring and its gains cross to Core Audio.
#import <AVFoundation/AVFoundation.h>
#import <AudioToolbox/AudioToolbox.h>
#include <algorithm>
#include <atomic>
#include <memory>
#include <vector>

namespace {
constexpr unsigned Rate = 48000;
constexpr unsigned Capacity = 24 * Rate; // relays send several seconds in their first burst
constexpr unsigned SerialRate = 44100; // DA810 McASP0
constexpr unsigned VoiceRate = 22050; // SH-4 SSI0
enum class Input { Radio, McASP, SSI };
enum State : unsigned { Idle, Connecting, Playing, Failed };

// A retune invalidates the previous station immediately. A late delegate or
// render callback cannot publish a state for a different station.
std::atomic<unsigned> request{Idle};
std::atomic<float> programGain{1.f};
std::atomic<uint64_t> frames{0}, underruns{0}, dropped{0};
dispatch_queue_t worker = dispatch_queue_create("comand.radio", DISPATCH_QUEUE_SERIAL);

struct Settings {
    int treble, bass, balance, fader;
    bool muted;
};
Settings controls{};

struct Ring {
    struct Frame { float l, r; };
    std::vector<Frame> samples = std::vector<Frame>(Capacity);
    std::atomic<uint64_t> head{0}, tail{0};
    std::atomic<float> left{0}, right{0};
    float gainL = 0, gainR = 0;
    bool buffering = true;
    Input input = Input::Radio;

    void gains(Settings s, bool initial) {
        // The front of the car is up on AVUnit's fader, where values are positive.
        const float front = s.muted ? 0 : (10 + std::min(s.fader, 0)) / 10.f;
        left = front * (10 - std::max(s.balance, 0)) / 10.f;
        right = front * (10 + std::min(s.balance, 0)) / 10.f;
        if (initial) {
            gainL = left;
            gainR = right;
        }
    }

    template <typename Read> void push(size_t length, Read sample) {
        const auto start = head.load(std::memory_order_relaxed);
        const auto free = Capacity - (start - tail.load(std::memory_order_acquire));
        const auto count = std::min<uint64_t>(free, length);
        for (size_t i = 0; i < count; ++i)
            samples[(start + i) % Capacity] = sample(i);
        head.store(start + count, std::memory_order_release);
        if (count < length)
            dropped += length - count;
    }

    // No locks, allocations or Objective-C messages in the render callback.
    void render(unsigned ticket, unsigned n, float *l, float *r, std::atomic<float> *mix) {
        auto start = tail.load(std::memory_order_relaxed);
        auto have = head.load(std::memory_order_acquire) - start;
        // The CE clock can run faster than wall time. Keep recent game effects
        // within a quarter second. Navigation prompts have no stream ticket.
        if (ticket && input == Input::SSI && have > VoiceRate / 4) {
            auto skip = have - VoiceRate / 4;
            start += skip;
            have -= skip;
            dropped += skip;
        }
        unsigned count = std::min<uint64_t>(n, have);
        if (ticket) {
            unsigned state = request.load();
            if (state != (ticket | Connecting) && state != (ticket | Playing)) {
                count = 0;
            } else if (input == Input::SSI) {
                // Start with the first DMA block. Silence between effects is normal.
                if (count && state == (ticket | Connecting))
                    request.compare_exchange_strong(state, ticket | Playing);
            } else if (buffering && have < (input == Input::McASP ? SerialRate / 4 : Rate / 2)) {
                count = 0;
            } else {
                buffering = count < n;
                if (buffering) ++underruns;
                request.compare_exchange_strong(state, ticket | (buffering ? Connecting : Playing));
            }
        }
        const float program = mix && input != Input::SSI ? mix->load() : 1.f;
        const float targetL = left.load() * program, targetR = right.load() * program;
        bool signal = false;
        for (unsigned i = 0; i < count; ++i) {
            const auto &s = samples[(start + i) % Capacity];
            // Smooth balance, fader and mute changes over about 5 ms.
            gainL += (targetL - gainL) * 0.004158f;
            gainR += (targetR - gainR) * 0.004158f;
            l[i] = s.l * gainL;
            r[i] = s.r * gainR;
            signal |= s.l != 0 || s.r != 0;
        }
        std::fill(l + count, l + n, 0.f);
        std::fill(r + count, r + n, 0.f);
        tail.store(start + count, std::memory_order_release);
        // Release program sound at the last played sample. The VM clock
        // can be several times slower than the device rendering this block.
        if (mix && input == Input::SSI && count && count == have) *mix = 1.f;
        if (ticket && signal) frames += count;
    }
};

bool connectNodes(AVAudioEngine *engine, AVAudioNode *from, AVAudioNode *to, AVAudioFormat *fmt) {
#if __MAC_OS_X_VERSION_MIN_REQUIRED >= 270000
    return [engine connect:from to:to format:fmt error:nil];
#else
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 270000
    if (@available(macOS 27, *))
        return [engine connect:from to:to format:fmt error:nil];
#endif
    [engine connect:from to:to format:fmt];
    return true;
#endif
}

// One decoder and engine per station. The offline checks use exactly this graph.
struct Player {
    std::shared_ptr<Ring> ring = std::make_shared<Ring>();
    AVAudioEngine *engine = [AVAudioEngine new];
    AVAudioUnitEQ *eq = [[AVAudioUnitEQ alloc] initWithNumberOfBands:2];
    AVAudioFormat *output = nil;
    AVAudioFormat *input = nil;
    AVAudioConverter *converter = nil;
    AudioFileStreamID parser = nullptr;
    bool failed = false;

    ~Player() {
        if (parser) AudioFileStreamClose(parser);
    }

    void settings(Settings s, bool initial = false) {
        ring->gains(s, initial);
        eq.bands[0].gain = s.bass;
        eq.bands[1].gain = s.treble;
    }

    bool start(unsigned ticket, Settings s, bool liveVoice = false) {
        if (ring->input == Input::Radio && AudioFileStreamOpen(this, property, packets, kAudioFileMP3Type, &parser))
            return false;
        unsigned hz = ring->input == Input::SSI ? VoiceRate : ring->input == Input::McASP ? SerialRate : Rate;
        output = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:hz channels:2];
        NSError *error = nil;
        bool live = ticket || liveVoice;
        if (!live && ![engine enableManualRenderingMode:AVAudioEngineManualRenderingModeOffline
                                                 format:output maximumFrameCount:512 error:&error])
            return false;
        eq.bands[0].filterType = AVAudioUnitEQFilterTypeLowShelf;
        eq.bands[0].frequency = 200;
        eq.bands[1].filterType = AVAudioUnitEQFilterTypeHighShelf;
        eq.bands[1].frequency = 4000;
        eq.bands[0].bypass = eq.bands[1].bypass = NO;
        eq.globalGain = -10; // fixed headroom for the guest's +10 dB boosts
        settings(s, true);
        auto buffer = ring;
        AVAudioSourceNode *source = [[AVAudioSourceNode alloc] initWithFormat:output
            renderBlock:^OSStatus(BOOL *, const AudioTimeStamp *, AVAudioFrameCount n, AudioBufferList *out) {
                buffer->render(ticket, n, (float *)out->mBuffers[0].mData,
                               (float *)out->mBuffers[1].mData, live ? &programGain : nullptr);
                return noErr;
            }];
        [engine attachNode:source];
        [engine attachNode:eq];
        AVAudioNode *sink = live ? engine.mainMixerNode : engine.outputNode;
        return connectNodes(engine, source, eq, output) && connectNodes(engine, eq, sink, output)
            && [engine startAndReturnError:&error];
    }

    bool feed(const uint8_t *bytes, size_t length) {
        if (ring->input == Input::SSI) {
            // Each SSI0 DMA word packs a pair of signed 16-bit samples.
            if (length % 4 || length / 4 > Capacity) return false;
            ring->push(length / 4, [bytes](size_t i) {
                int16_t pair[2];
                memcpy(pair, bytes + 4 * i, sizeof(pair));
                return Ring::Frame{pair[0] * 0x1p-15f, pair[1] * 0x1p-15f};
            });
            return true;
        }
        if (ring->input == Input::McASP) {
            // Interleaved little-endian Q31, two successive slots on AXR7.
            if (length % 8) return false;
            ring->push(length / 8, [bytes](size_t i) {
                int32_t pair[2];
                memcpy(pair, bytes + 8 * i, sizeof(pair));
                return Ring::Frame{pair[0] * 0x1p-31f, pair[1] * 0x1p-31f};
            });
            return true;
        }
        while (length && !failed) {
            const UInt32 n = std::min<size_t>(length, 2048);
            if (AudioFileStreamParseBytes(parser, n, bytes, 0)) return false;
            length -= n;
            bytes += n;
        }
        return !failed;
    }

    static void property(void *ctx, AudioFileStreamID file, AudioFileStreamPropertyID key,
                         AudioFileStreamPropertyFlags *) {
        if (key != kAudioFileStreamProperty_ReadyToProducePackets) return;
        auto &d = *static_cast<Player *>(ctx);
        AudioStreamBasicDescription fmt{};
        UInt32 size = sizeof(fmt);
        if (AudioFileStreamGetProperty(file, kAudioFileStreamProperty_DataFormat, &size, &fmt)
            || fmt.mFormatID != kAudioFormatMPEGLayer3 || fmt.mSampleRate < 8000
            || fmt.mSampleRate > Rate || !fmt.mChannelsPerFrame || fmt.mChannelsPerFrame > 2) {
            d.failed = true;
            return;
        }
        d.input = [[AVAudioFormat alloc] initWithStreamDescription:&fmt];
        d.converter = [[AVAudioConverter alloc] initFromFormat:d.input toFormat:d.output];
        if (fmt.mChannelsPerFrame == 1) d.converter.channelMap = @[@0, @0];
        d.failed = !d.converter;
    }

    static void packets(void *ctx, UInt32 bytes, UInt32 count, const void *data,
                        AudioStreamPacketDescription *descs) {
        auto &d = *static_cast<Player *>(ctx);
        if (!d.converter || !descs || !count || count > 256 || bytes > 2048 * count) {
            d.failed = true;
            return;
        }
        AVAudioCompressedBuffer *in = [[AVAudioCompressedBuffer alloc]
            initWithFormat:d.input packetCapacity:count maximumPacketSize:2048];
        if (!in.packetDescriptions || bytes > in.byteCapacity) {
            d.failed = true;
            return;
        }
        memcpy(in.data, data, bytes);
        memcpy(in.packetDescriptions, descs, count * sizeof(*descs));
        in.byteLength = bytes;
        in.packetCount = count;
        AVAudioFrameCount capacity = 4096 + ceil(count * 1152.0 * Rate / d.input.sampleRate);
        AVAudioPCMBuffer *pcm = [[AVAudioPCMBuffer alloc] initWithPCMFormat:d.output
                                                             frameCapacity:capacity];
        __block bool used = false;
        NSError *error = nil;
        auto status = [d.converter convertToBuffer:pcm error:&error
            withInputFromBlock:^AVAudioBuffer *(AVAudioPacketCount, AVAudioConverterInputStatus *s) {
                if (used) {
                    *s = AVAudioConverterInputStatus_NoDataNow;
                    return nil;
                }
                used = true;
                *s = AVAudioConverterInputStatus_HaveData;
                return in;
            }];
        if (status == AVAudioConverterOutputStatus_Error) d.failed = true;
        else if (pcm.frameLength) {
            auto channels = pcm.floatChannelData;
            d.ring->push(pcm.frameLength, [channels](size_t i) {
                return Ring::Frame{channels[0][i], channels[1][i]};
            });
        }
    }
};
}

@interface FMStation : NSObject <NSURLSessionDataDelegate> {
@public
    Player player;
    NSURLSession *session;
    unsigned ticket;
    uint64_t received, consumed;
    double progress;
}
- (void)stop;
- (void)watch;
@end

static FMStation *station;
static std::unique_ptr<Player> guidance;

static void stopGuidance() {
    if (guidance) {
        [guidance->engine stop];
        guidance.reset();
    }
    programGain = 1.f;
}

@implementation FMStation
- (void)stop {
    [session invalidateAndCancel];
    session = nil;
    [player.engine stop];
}

- (void)fail {
    if (station != self) return;
    unsigned state = request.load();
    while ((state & ~3u) == ticket && !request.compare_exchange_weak(state, ticket | Failed)) {}
    [self stop];
    station = nil;
}

- (void)watch {
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC), worker, ^{
        if (station != self) return;
        auto &ring = *self->player.ring;
        auto read = ring.tail.load(), written = ring.head.load();
        const double now = NSProcessInfo.processInfo.systemUptime;
        if (read != self->consumed || written != self->received) self->progress = now;
        self->consumed = read;
        self->received = written;
        if (!self->player.engine.running || now - self->progress >= 10)
            [self fail];
        else
            [self watch];
    });
}

- (void)URLSession:(NSURLSession *)s task:(NSURLSessionTask *)t
    willPerformHTTPRedirection:(NSHTTPURLResponse *)response newRequest:(NSURLRequest *)url
    completionHandler:(void (^)(NSURLRequest *))completion {
    completion(nil);
}

- (void)URLSession:(NSURLSession *)s dataTask:(NSURLSessionDataTask *)t
    didReceiveResponse:(NSURLResponse *)response
    completionHandler:(void (^)(NSURLSessionResponseDisposition))completion {
    BOOL valid = station == self && [response isKindOfClass:NSHTTPURLResponse.class]
        && [(NSHTTPURLResponse *)response statusCode] == 200
        && [response.MIMEType.lowercaseString isEqualToString:@"audio/mpeg"];
    completion(valid ? NSURLSessionResponseAllow : NSURLSessionResponseCancel);
    if (!valid) [self fail];
}

- (void)URLSession:(NSURLSession *)s dataTask:(NSURLSessionDataTask *)t didReceiveData:(NSData *)data {
    if (station == self && !player.feed((const uint8_t *)data.bytes, data.length)) [self fail];
}

- (void)URLSession:(NSURLSession *)s task:(NSURLSessionTask *)t didCompleteWithError:(NSError *)error {
    // All five stations are continuous streams. Even a clean EOF needs a retry.
    [self fail];
}
@end

extern "C" void audio_settings(int treble, int bass, int balance, int fader, int muted) {
    Settings s{treble, bass, balance, fader, muted != 0};
    dispatch_async(worker, ^{
        controls = s;
        if (station) station->player.settings(s);
        if (s.muted) stopGuidance();
        if (guidance) guidance->settings(s);
    });
}

extern "C" void audio_play(const char *url) {
    NSURL *feed = [NSURL URLWithString:@(url)];
    unsigned ticket = (request.load() & ~3u) + 4;
    request = ticket | Connecting;
    dispatch_async(worker, ^{
        if (request.load() != (ticket | Connecting)) return;
        [station stop];
        station = [FMStation new];
        station->ticket = ticket;
        if (![feed.scheme isEqual:@"https"] || ![feed.host isEqual:@"wxradio.org"]
            || !station->player.start(ticket, controls)) {
            [station fail];
            return;
        }
        NSURLSessionConfiguration *cfg = NSURLSessionConfiguration.ephemeralSessionConfiguration;
        cfg.HTTPShouldSetCookies = NO;
        cfg.URLCredentialStorage = nil;
        cfg.URLCache = nil;
        cfg.timeoutIntervalForRequest = 10;
        NSOperationQueue *delivery = [NSOperationQueue new];
        delivery.maxConcurrentOperationCount = 1;
        delivery.underlyingQueue = worker;
        station->session = [NSURLSession sessionWithConfiguration:cfg delegate:station delegateQueue:delivery];
        NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:feed];
        [req setValue:@"0" forHTTPHeaderField:@"Icy-MetaData"];
        [req setValue:@"COMAND-Mac/1.0 (local radio player)" forHTTPHeaderField:@"User-Agent"];
        [[station->session dataTaskWithRequest:req] resume];
        station->progress = NSProcessInfo.processInfo.systemUptime;
        [station watch];
    });
}

// Stream the board's decoded stereo pairs from either the DSP or CE's wave device.
extern "C" void audio_pcm(const uint8_t *bytes, size_t length, int first, int ssi) {
    Input input = ssi ? Input::SSI : Input::McASP;
    NSData *chunk = [NSData dataWithBytes:bytes length:length];
    unsigned ticket = request.load() & ~3u;
    if (first) {
        ticket += 4;
        request = ticket | Connecting;
    }
    dispatch_async(worker, ^{
        if ((request.load() & ~3u) != ticket) return;
        if (first) {
            [station stop];
            station = [FMStation new];
            station->ticket = ticket;
            station->player.ring->input = input;
            if (!station->player.start(ticket, controls)) {
                [station fail];
                return;
            }
        }
        if (station && station->player.ring->input == input &&
            !station->player.feed((const uint8_t *)chunk.bytes, chunk.length))
            [station fail];
    });
}

// CE opens and closes SSI0 for each spoken instruction. Buffer the whole
// prompt so slow virtual time cannot insert gaps between words. Its player
// has no station ticket. Retuning must not cancel a direction or vice versa.
extern "C" void audio_voice(const uint8_t *bytes, size_t length, float gain) {
    NSData *pcm = [NSData dataWithBytes:bytes length:length];
    dispatch_async(worker, ^{
        stopGuidance();
        if (!pcm.length || controls.muted) return;
        auto p = std::make_unique<Player>();
        p->ring->input = Input::SSI;
        if (!p->feed((const uint8_t *)pcm.bytes, pcm.length)) return;
        programGain = gain;
        if (!p->start(0, controls, true)) {
            programGain = 1.f;
            return;
        }
        guidance = std::move(p);
        // Release the engine after its output has drained, including on
        // a device failure. A new direction owns a different buffer.
        std::weak_ptr<Ring> buffer = guidance->ring;
        auto duration = pcm.length * NSEC_PER_SEC / (VoiceRate * 4);
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, duration + NSEC_PER_SEC), worker, ^{
            if (guidance && guidance->ring == buffer.lock()) stopGuidance();
        });
    });
}

extern "C" int audio_state() { return request.load() & 3; }
extern "C" uint64_t audio_frames() { return frames.load(); }
extern "C" uint64_t audio_underruns() { return underruns.load(); }
extern "C" uint64_t audio_dropped() { return dropped.load(); }

extern "C" void audio_stop() {
    request = (request.load() & ~3u) + 4;
    dispatch_async(worker, ^{
        [station stop];
        station = nil;
    });
}

extern "C" void audio_drain() {
    dispatch_sync(worker, ^{});
}

// Feed only in-memory test packets. No network connection or hardware output.
static int renderOffline(const uint8_t *data, size_t size, float *dst, int cap, Input input) {
    @autoreleasepool {
        audio_drain();
        Player p;
        p.ring->input = input;
        if (!p.start(0, controls) || !p.feed(data, size)) return -1;
        auto total = std::min<int>(p.ring->head.load(), cap);
        AVAudioPCMBuffer *out = [[AVAudioPCMBuffer alloc] initWithPCMFormat:p.output frameCapacity:512];
        for (int pos = 0; pos < total;) {
            NSError *error = nil;
            auto n = std::min(512, total - pos);
            if ([p.engine renderOffline:n toBuffer:out error:&error]
                    != AVAudioEngineManualRenderingStatusSuccess || !out.frameLength) return -1;
            for (unsigned i = 0; i < out.frameLength; i++, pos++) {
                dst[2 * pos] = out.floatChannelData[0][i];
                dst[2 * pos + 1] = out.floatChannelData[1][i];
            }
        }
        [p.engine stop];
        return total;
    }
}

extern "C" int audio_render_offline(const uint8_t *data, size_t size, float *dst, int cap) {
    return renderOffline(data, size, dst, cap, Input::Radio);
}

extern "C" int audio_render_pcm_offline(const uint8_t *data, size_t size, float *dst, int cap) {
    return renderOffline(data, size, dst, cap, Input::McASP);
}

extern "C" int audio_render_voice_offline(const uint8_t *data, size_t size, float *dst, int cap) {
    return renderOffline(data, size, dst, cap, Input::SSI);
}
