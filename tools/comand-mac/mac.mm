// Cocoa front end for the HU45 user mode interpreter. All images live in memory.
// The main thread runs AppKit alone. The guest runs on one other thread, which
// meets it in the input queue and the latest frame.
#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreText/CoreText.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <deque>
#include <libproc.h>
#include <mutex>
#include <time.h>
#include <vector>
#include "sdk/sdk.h"

static constexpr int W = 800, H = 480;
static NSBitmapImageRep *surface;
static NSMutableDictionary<NSNumber *, NSImage *> *textures;
static NSGraphicsContext *drawing;
static NSImage *frameImage;
static NSMutableDictionary<NSString *, NSFont *> *fonts;
static NSWindow *window;
static NSString *const title = @"COMAND  ·  NTG4.5    —    13/22.00    ·    SH-4";

// One raw input. Keys are classified when the guest takes them.
struct Input {
    int action; // set for pointer and wheel, 0 for a key
    unsigned short code;
    NSString *chars, *plain;
    NSEventModifierFlags flags;
    bool repeat;
    int x, y;
    double when; // the event's timestamp
};
static constexpr size_t QUEUE = 256;
// `lock` guards the queue, the frame and the measurements.
static std::mutex lock;
static std::condition_variable arrived;
static std::deque<Input> inputs;
static uint64_t pushed = 0;
static std::atomic<bool> closed{false}, quitting{false};

// Keep keypad aliases in the upper word until polling so each releases independently.
static bool sdkMode, sdkExtended;
static uint64_t held, tapped;
static unsigned modifiers;
static uint64_t sdkKey(unsigned short code) {
    switch (code) {
    case 126: return SDK_UP;
    case 125: return SDK_DOWN;
    case 123: return SDK_LEFT;
    case 124: return SDK_RIGHT;
    case 49: return SDK_ACTION; // space
    case 53: return SDK_BACK;   // escape
    case 36: return SDK_ENTER;
    case 76: return uint64_t(SDK_ENTER) << 32;
    }
    if (!sdkExtended)
        return 0;
    switch (code) {
    case 3: return SDK_FIRE; // F or Control
    case 48: return SDK_TAB;
    case 13: return SDK_W;
    case 0: return SDK_A;
    case 1: return SDK_S;
    case 2: return SDK_D;
    case 16: return SDK_Y;
    case 45: return SDK_N;
    case 18: return SDK_1;
    case 19: return SDK_2;
    case 20: return SDK_3;
    case 21: return SDK_4;
    case 23: return SDK_5;
    case 22: return SDK_6;
    case 26: return SDK_7;
    case 43: return SDK_COMMA;
    case 47: return SDK_PERIOD;
    case 27: return SDK_MINUS;
    case 24: return SDK_EQUALS;
    case 78: return uint64_t(SDK_MINUS) << 32;
    case 69: return uint64_t(SDK_EQUALS) << 32;
    case 35: return SDK_P;
    case 120: return SDK_F2;
    case 99: return SDK_F3;
    case 51: return SDK_BACKSPACE;
    default: return 0;
    }
}

extern "C" int64_t mac_sdk_keys(int extended) {
    std::lock_guard<std::mutex> guard(lock);
    sdkMode = true;
    // Keep tracking releases even if an app also polls the basic button word.
    sdkExtended |= extended != 0;
    uint64_t state = held | tapped;
    tapped = 0;
    unsigned keys = unsigned(state) | unsigned(state >> 32) | modifiers;
    if (!extended)
        keys = (keys & 63) | ((keys & SDK_ENTER) ? unsigned(SDK_ACTION) : 0);
    return closed ? -1 : int64_t(keys);
}

static bool sdkInput(NSEvent *event, bool down) {
    std::lock_guard<std::mutex> guard(lock);
    if (!sdkMode || (sdkExtended && down && (event.modifierFlags & NSEventModifierFlagCommand)))
        return false;
    uint64_t bit = sdkKey(event.keyCode);
    // An unmapped game key (especially Q next to W) isn't a COMAND shortcut.
    if (!bit && !sdkExtended)
        return false;
    if (!down) {
        held &= ~bit;
    } else if (!event.isARepeat) {
        // Retain a tap that fell entirely between guest polls.
        tapped |= bit & ~held;
        held |= bit;
    }
    ++pushed;
    return true;
}

static void onMain(void (^block)()) {
    if (NSThread.isMainThread)
        block();
    else
        dispatch_sync(dispatch_get_main_queue(), block);
}
static double uptime() {
    return NSProcessInfo.processInfo.systemUptime;
}

// Measurements in milliseconds, taken only when asked for.
struct Series {
    std::vector<double> values;
    void add(double since) { values.push_back((uptime() - since) * 1000); }
    double at(double part) {
        if (values.empty())
            return 0;
        std::sort(values.begin(), values.end());
        return values[std::min(values.size() - 1, size_t(values.size() * part))];
    }
};
static std::atomic<bool> timing{false};
static Series passes, busy, lateness, queued, waited, frames, draws;
static double passStarted, passCpu, fired, taken, swapped, closedAt;
// This thread's own processor time, which leaves out the time other processes held it off.
static double cpuTime() {
    return clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID) / 1e9;
}

static NSColor *color(uint32_t c) {
    return [NSColor colorWithSRGBRed:((c >> 16) & 255) / 255.0
                               green:((c >> 8) & 255) / 255.0
                                blue:(c & 255) / 255.0
                               alpha:(c >> 24) / 255.0];
}
static NSRect area(NSArray *cmd) {
    return NSMakeRect([cmd[1] doubleValue], H - [cmd[2] doubleValue] - [cmd[4] doubleValue],
                      [cmd[3] doubleValue], [cmd[4] doubleValue]);
}
static void drawItem(NSArray *c) {
    NSString *op = c[0];
    NSRect rect = area(c);
    if ([op isEqual:@"texture"]) {
        NSImage *img = textures[c[5]];
        NSRect src = NSZeroRect;
        if (c.count == 9) {
            src = NSMakeRect([c[7] doubleValue], img.size.height - [c[8] doubleValue] - rect.size.height,
                             rect.size.width, rect.size.height);
        }
        [img drawInRect:rect
                  fromRect:src
                 operation:NSCompositingOperationSourceOver
                  fraction:[c[6] doubleValue]
            respectFlipped:NO
                     hints:nil];
        return;
    }
    NSColor *ink = color([c[5] unsignedIntValue]);
    [ink set];
    if ([op isEqual:@"rect"]) {
        NSRectFillUsingOperation(rect, NSCompositingOperationSourceOver);
    } else if ([op isEqual:@"ramp"]) {
        NSGradient *grad =
            [[NSGradient alloc] initWithStartingColor:ink
                                          endingColor:color([c[6] unsignedIntValue])];
        [grad drawInRect:rect angle:[c[7] doubleValue]];
    } else if ([op isEqual:@"text"]) {
        double sz = [c[6] doubleValue];
        NSString *str = c[7];
        int alignment = [c[8] intValue];
        NSFont *base = fonts[c[9]];
        CTFontRef f =
            CTFontCreateCopyWithAttributes((__bridge CTFontRef)base, sz, nullptr, nullptr);
        // The CE labels have a little more space between glyphs than the
        // CoreText default, especially in the regular face used by the menus.
        CGFloat tracking = [c[10] boolValue] || sz < 35 ? 0 : 0.6;
        NSDictionary *attr = @{
            NSFontAttributeName : (__bridge NSFont *)f,
            NSForegroundColorAttributeName : ink,
            NSKernAttributeName : @(tracking)
        };
        NSAttributedString *lineText = [[NSAttributedString alloc] initWithString:str
                                                                       attributes:attr];
        CTLineRef line = CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)lineText);
        CGFloat width = CTLineGetTypographicBounds(line, nullptr, nullptr, nullptr);
        CGFloat scale = width > rect.size.width ? rect.size.width / width : 1;
        bool italic = [c[10] boolValue];
        CGFloat slant = italic ? 0.20 : 0;
        CGFloat x = rect.origin.x + (rect.size.width - width * scale) * 0.5 * alignment -
                    CTFontGetCapHeight(f) * slant * 0.5;
        CGFloat y = NSMidY(rect) - CTFontGetCapHeight(f) * 0.5 + 1;
        CGContextRef ctx = drawing.CGContext;
        CGContextSaveGState(ctx);
        CGContextTranslateCTM(ctx, round(x), round(y));
        CGContextScaleCTM(ctx, scale, 1);
        CGContextSetTextMatrix(ctx, CGAffineTransformMake(1, 0, slant, 1, 0, 0));
        CGContextSetTextPosition(ctx, 0, 0);
        CTLineDraw(line, ctx);
        CGContextRestoreGState(ctx);
        CFRelease(line);
        CFRelease(f);
    }
}
static NSBitmapImageRep *raster(int w, int h) {
    return [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL
                                                   pixelsWide:w
                                                   pixelsHigh:h
                                                bitsPerSample:8
                                              samplesPerPixel:4
                                                     hasAlpha:YES
                                                     isPlanar:NO
                                               colorSpaceName:NSDeviceRGBColorSpace
                                                 bitmapFormat:NSBitmapFormatAlphaNonpremultiplied
                                                  bytesPerRow:w * 4
                                                 bitsPerPixel:32];
}
static void application() {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
}
extern "C" int mac_start() {
    @autoreleasepool {
        onMain(^{
            application();
        });
        textures = [NSMutableDictionary dictionary];
        fonts = [NSMutableDictionary dictionary];
        return 1;
    }
}
// Private CoreText faces. Never install a font or register it with the OS.
extern "C" int mac_font(const char *name, const void *ptr, unsigned length) {
    @autoreleasepool {
        NSData *bytes = [NSData dataWithBytes:ptr length:length];
        CGDataProviderRef data = CGDataProviderCreateWithCFData((__bridge CFDataRef)bytes);
        CGFontRef face = CGFontCreateWithDataProvider(data);
        CGDataProviderRelease(data);
        if (!face)
            return 0;
        NSFont *font = CFBridgingRelease(CTFontCreateWithGraphicsFont(face, 40, nullptr, nullptr));
        CGFontRelease(face);
        NSString *family = [NSString stringWithUTF8String:name];
        if (!font || ![font.fontName isEqualToString:family])
            return 0;
        fonts[family] = font;
        return 1;
    }
}
static bool beginFrame() {
    // AppKit draws into a premultiplied RGBA surface at the device's resolution.
    surface = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL
                                                      pixelsWide:W
                                                      pixelsHigh:H
                                                   bitsPerSample:8
                                                 samplesPerPixel:4
                                                        hasAlpha:YES
                                                        isPlanar:NO
                                                  colorSpaceName:NSDeviceRGBColorSpace
                                                     bytesPerRow:W * 4
                                                    bitsPerPixel:32];
    drawing = [NSGraphicsContext graphicsContextWithBitmapImageRep:surface];
    return drawing != nil;
}
extern "C" int mac_texture(int tag, const void *ptr, unsigned length, int w, int h) {
    @autoreleasepool {
        if (w == 0 && h == 0) {
            NSData *src = [NSData dataWithBytes:ptr length:length];
            NSImage *img = [[NSImage alloc] initWithData:src];
            if (!img || !img.isValid)
                return 0;
            textures[@(tag)] = img;
        } else if (w > 0 && h > 0 && w <= 2048 && h <= 2048 && w * h * 4 == int(length)) {
            NSBitmapImageRep *rep = raster(w, h);
            memcpy(rep.bitmapData, ptr, length);
            NSImage *img = [[NSImage alloc] initWithSize:NSMakeSize(w, h)];
            [img addRepresentation:rep];
            textures[@(tag)] = img;
        } else
            return 0;
        return 1;
    }
}
extern "C" int mac_paint(const char *json) {
    @autoreleasepool {
        NSData *bytes = [NSData dataWithBytes:json length:strlen(json)];
        NSArray *list = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:nullptr];
        if (!list || !beginFrame())
            return 0;
        [NSGraphicsContext saveGraphicsState];
        NSGraphicsContext.currentContext = drawing;
        drawing.imageInterpolation = NSImageInterpolationHigh;
        [[NSColor blackColor] setFill];
        NSRectFill(NSMakeRect(0, 0, W, H));
        for (NSArray *item in list)
            drawItem(item);
        [NSGraphicsContext restoreGraphicsState];
        NSImage *image = [[NSImage alloc] initWithSize:NSMakeSize(W, H)];
        image.cacheMode = NSImageCacheNever;
        [image addRepresentation:surface];
        std::lock_guard<std::mutex> guard(lock);
        frameImage = image;
        if (timing) {
            swapped = uptime();
            if (taken)
                frames.add(taken);
            taken = 0;
        }
        return 1;
    }
}
extern "C" int mac_png(const char *path) {
    @autoreleasepool {
        __block NSBitmapImageRep *shot = nil;
        onMain(^{
            if (!window.isVisible || !window.contentView)
                return;
            NSView *display = window.contentView;
            [display displayIfNeeded];
            shot = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL
                                                           pixelsWide:W
                                                           pixelsHigh:H
                                                        bitsPerSample:8
                                                      samplesPerPixel:4
                                                             hasAlpha:YES
                                                             isPlanar:NO
                                                       colorSpaceName:NSDeviceRGBColorSpace
                                                          bytesPerRow:W * 4
                                                         bitsPerPixel:32];
            shot.size = display.bounds.size;
            [display cacheDisplayInRect:display.bounds toBitmapImageRep:shot];
        });
        if (!shot)
            return 0;
        NSData *png = [shot representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
        return [png writeToFile:[NSString stringWithUTF8String:path] atomically:YES];
    }
}
// The window never requests system-wide input.
static int typing = 0; // the guest thread's own

extern "C" void mac_text_entry(int on) {
    typing = on;
}

static void push(const Input &input) {
    std::lock_guard<std::mutex> guard(lock);
    // A held key waits for the guest instead of piling up behind it.
    if (closed || (input.repeat && !inputs.empty()))
        return;
    if (inputs.size() >= QUEUE) {
        NSBeep();
        return;
    }
    if (timing)
        queued.add(input.when);
    inputs.push_back(input);
    ++pushed;
    arrived.notify_one();
}
// The window is gone. Whatever still waits for the guest goes with it.
static void finish() {
    std::lock_guard<std::mutex> guard(lock);
    if (closed)
        return;
    closed = true;
    closedAt = uptime();
    inputs.clear();
    arrived.notify_all();
}

@interface HUDisplay : NSView <NSWindowDelegate>
@end

@implementation HUDisplay
- (BOOL)acceptsFirstResponder {
    return YES;
}
- (BOOL)acceptsFirstMouse:(NSEvent *)event {
    return YES;
}
- (void)drawRect:(NSRect)dirty {
    NSImage *image;
    double published;
    {
        std::lock_guard<std::mutex> guard(lock);
        image = frameImage;
        published = swapped;
        swapped = 0;
    }
    [[NSColor blackColor] setFill];
    NSRectFill(self.bounds);
    [image drawInRect:self.bounds
             fromRect:NSZeroRect
            operation:NSCompositingOperationCopy
             fraction:1.0
       respectFlipped:NO
                hints:nil];
    if (published) {
        std::lock_guard<std::mutex> guard(lock);
        draws.add(published);
    }
}
- (void)windowWillClose:(NSNotification *)notification {
    finish();
}
- (void)keyDown:(NSEvent *)event {
    if (sdkInput(event, true))
        return;
    push({0, event.keyCode, event.characters, event.charactersIgnoringModifiers,
          event.modifierFlags, bool(event.isARepeat), 0, 0, event.timestamp});
}
- (void)keyUp:(NSEvent *)event {
    sdkInput(event, false);
}
- (void)flagsChanged:(NSEvent *)event {
    std::lock_guard<std::mutex> guard(lock);
    if (!sdkExtended)
        return;
    NSEventModifierFlags flags = event.modifierFlags;
    if (flags & NSEventModifierFlagCommand) {
        // AppKit may consume key-up events while handling a shortcut.
        held = tapped = modifiers = 0;
    } else {
        unsigned next = (flags & NSEventModifierFlagControl ? SDK_FIRE : 0) |
                        (flags & NSEventModifierFlagShift ? SDK_RUN : 0) |
                        (flags & NSEventModifierFlagOption ? SDK_STRAFE : 0);
        tapped |= next & ~modifiers;
        modifiers = next;
    }
    ++pushed;
}
- (void)windowDidResignKey:(NSNotification *)notification {
    std::lock_guard<std::mutex> guard(lock);
    held = tapped = modifiers = 0;
}
- (void)scrollWheel:(NSEvent *)e {
    if (e.momentumPhase != NSEventPhaseNone)
        return;
    CGFloat delta =
        fabs(e.scrollingDeltaY) >= fabs(e.scrollingDeltaX) ? e.scrollingDeltaY : e.scrollingDeltaX;
    if (fabs(delta) >= (e.hasPreciseScrollingDeltas ? 2.5 : 0.1))
        push({delta < 0 ? 8 : 7, 0, nil, nil, 0, false, 0, 0, e.timestamp});
}
- (void)mouseDown:(NSEvent *)event {
    NSPoint pos = [self convertPoint:event.locationInWindow fromView:nil];
    push({4, 0, nil, nil, 0, false, int(W * pos.x / self.bounds.size.width),
          int(H - H * pos.y / self.bounds.size.height), event.timestamp});
}
- (void)rightMouseDown:(NSEvent *)event {
    push({2, 0, nil, nil, 0, false, 0, 0, event.timestamp});
}
@end

// The action of a key in the guest's present typing mode: 0 for none, -1 to close.
static int classify(const Input &input) {
    if (input.action)
        return input.action;
    if (typing && !(input.flags & (NSEventModifierFlagCommand | NSEventModifierFlagControl))) {
        if (input.code == 51)
            return 9;
        NSString *chars = input.chars;
        if (chars.length == 1) {
            unichar ch = [chars characterAtIndex:0];
            // The full keyboard also has accented Latin, Russian and the euro sign.
            bool wide = ch == ' ' || (ch >= 0xA1 && ch <= 0x024F) ||
                        (ch >= 0x0410 && ch <= 0x044F) || ch == 0x20AC;
            if ((ch >= '!' && ch <= '~') || (typing == 2 && wide))
                return 256 + ch;
        }
    }
    switch (input.code) {
    case 123:
        return 18;
    case 124:
        return 19;
    case 125:
        return 17;
    case 126:
        return 16;
    case 36:
    case 76:
    case 49:
        return 1;
    case 53:
    case 51:
        return 2;
    }
    NSString *key = input.plain.lowercaseString;
    if ([key isEqual:@"q"] ||
        ([key isEqual:@"w"] && (input.flags & NSEventModifierFlagCommand)))
        return -1;
    if ([key isEqual:@"s"])
        return 3;
    if ([key isEqual:@"f"])
        return 5;
    if ([key isEqual:@"i"] && !input.repeat)
        return 10;
    if ([key isEqual:@"m"] && !input.repeat)
        return 6;
    if ([key isEqual:@"c"] && !input.repeat)
        return 11;
    if ([key isEqual:@"u"] && !input.repeat)
        return 12;
    if ([key isEqual:@"+"] || [key isEqual:@"="])
        return 7;
    if ([key isEqual:@"-"])
        return 8;
    if (key.length == 1 && [key characterAtIndex:0] >= '0' && [key characterAtIndex:0] <= '9')
        return ((input.flags & NSEventModifierFlagOption) ? 40 : 30) + [key intValue];
    return 0;
}

extern "C" int mac_open() {
    @autoreleasepool {
        __block int opened = 0;
        onMain(^{
            if (closed) { // interrupted before there was a window to close
                opened = 1;
                return;
            }
            if (!frameImage || window)
                return;
            auto style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                         NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
            window = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, W, H)
                                                 styleMask:style
                                                   backing:NSBackingStoreBuffered
                                                     defer:NO];
            window.releasedWhenClosed = NO;
            // The closing fade keeps a closed window on screen for a quarter second.
            window.animationBehavior = NSWindowAnimationBehaviorNone;
            window.title = title;
            HUDisplay *display = [[HUDisplay alloc] initWithFrame:NSMakeRect(0, 0, W, H)];
            window.contentView = display;
            window.delegate = display;
            window.contentAspectRatio = NSMakeSize(W, H);
            window.contentMinSize = NSMakeSize(W / 2, H / 2);
            [window makeFirstResponder:display];
            [window center];
            [window orderFrontRegardless];
            [window display];
            opened = window.visible;
            // Opening the window is not part of what the run measures.
            std::lock_guard<std::mutex> guard(lock);
            passStarted = fired = swapped = 0;
            passes.values.clear();
            busy.values.clear();
            lateness.values.clear();
        });
        return opened;
    }
}
extern "C" int mac_present() {
    @autoreleasepool {
        dispatch_async(dispatch_get_main_queue(), ^{
            window.contentView.needsDisplay = YES;
        });
        return !closed;
    }
}
extern "C" void mac_status(const char *text) {
    @autoreleasepool {
        NSString *status = @(text);
        onMain(^{
            window.title =
                status.length ? [title stringByAppendingFormat:@"    ·    %@", status] : title;
        });
    }
}

// The capture tour and the checks go through this window's own responder. This never
// posts global events or changes the user's keyboard focus. `code` -1 is a click and
// -2 the close button. `flags` holds Option 1, auto-repeat 2, Command 4, key-up 8,
// Control 16, Shift 32 and flags-changed 64.
extern "C" int mac_input(int code, const char *text, int x, int y, int flags) {
    @autoreleasepool {
        NSString *chars = code >= 0 ? @(text) : nil;
        __block int taken = 0;
        onMain(^{
            if (closed || !window.isVisible)
                return;
            if (code == -2) {
                [window performClose:nil];
                taken = closed;
                return;
            }
            NSTimeInterval now = uptime();
            NSEvent *e;
            if (code == -1) {
                NSSize size = window.contentView.bounds.size;
                NSPoint p = NSMakePoint((x + 0.5) * size.width / W, (H - y - 0.5) * size.height / H);
                e = [NSEvent mouseEventWithType:NSEventTypeLeftMouseDown
                                       location:p
                                  modifierFlags:0
                                      timestamp:now
                                   windowNumber:window.windowNumber
                                        context:nil
                                    eventNumber:0
                                     clickCount:1
                                       pressure:1.0];
            } else {
                NSEventModifierFlags held = (flags & 1 ? NSEventModifierFlagOption : 0) |
                                            (flags & 4 ? NSEventModifierFlagCommand : 0) |
                                            (flags & 16 ? NSEventModifierFlagControl : 0) |
                                            (flags & 32 ? NSEventModifierFlagShift : 0);
                NSEventType type = flags & 64 ? NSEventTypeFlagsChanged :
                                   flags & 8 ? NSEventTypeKeyUp : NSEventTypeKeyDown;
                e = [NSEvent keyEventWithType:type
                                     location:NSZeroPoint
                                modifierFlags:held
                                    timestamp:now
                                 windowNumber:window.windowNumber
                                      context:nil
                                   characters:chars
                  charactersIgnoringModifiers:chars
                                    isARepeat:(flags & 2) != 0
                                      keyCode:code];
            }
            uint64_t before;
            {
                std::lock_guard<std::mutex> guard(lock);
                before = pushed;
            }
            [window sendEvent:e];
            std::lock_guard<std::mutex> guard(lock);
            taken = pushed != before;
        });
        return taken;
    }
}
// The guest's next input, waiting up to `ms`. -1 once the window is closed.
extern "C" int mac_poll(int ms, int *x, int *y) {
    @autoreleasepool {
        auto end = std::chrono::steady_clock::now() + std::chrono::milliseconds(ms);
        int action = 0;
        *x = *y = 0;
        {
            std::unique_lock<std::mutex> guard(lock);
            do {
                arrived.wait_until(guard, end, [] { return closed || !inputs.empty(); });
                if (closed)
                    return -1;
                if (inputs.empty())
                    return 0;
                Input input = inputs.front();
                inputs.pop_front();
                action = classify(input);
                *x = input.x;
                *y = input.y;
                if (action > 0 && timing) {
                    waited.add(input.when);
                    taken = uptime();
                }
            } while (!action && std::chrono::steady_clock::now() < end);
        }
        if (action < 0)
            onMain(^{
                [window performClose:nil];
                finish();
            });
        return action;
    }
}
extern "C" void mac_close() {
    @autoreleasepool {
        onMain(^{
            // An interrupt may have marked it closed with the window still on screen.
            if (window.visible || window.miniaturized)
                [window close];
            window = nil;
        });
    }
}

static void report() {
    std::lock_guard<std::mutex> guard(lock);
    rusage_info_v4 use = {};
    proc_pid_rusage(getpid(), RUSAGE_INFO_V4, (rusage_info_t *)&use);
    auto over = std::count_if(passes.values.begin(), passes.values.end(),
                              [](double ms) { return ms > 16; });
    printf("COMAND timing ms: main pass max %.1f (%td of %zu over 16), processor max %.1f, "
           "10 ms timer late max %.1f, "
           "input to queue max %.2f, queue wait max %.0f, key to frame p50/p95/max %.0f/%.0f/%.0f "
           "(%zu), publish to draw max %.1f, close to exit %.0f, footprint %llu MB (peak %llu)\n",
           passes.at(1), over, passes.values.size(), busy.at(1), lateness.at(1), queued.at(1), waited.at(1),
           frames.at(.5), frames.at(.95), frames.at(1), frames.values.size(), draws.at(1),
           closedAt ? (uptime() - closedAt) * 1000 : 0, use.ri_phys_footprint / 1'000'000,
           use.ri_lifetime_max_phys_footprint / 1'000'000);
    fflush(stdout);
}
static void measure() {
    CFRunLoopRef loop = CFRunLoopGetMain();
    auto observe = ^(CFRunLoopObserverRef, CFRunLoopActivity activity) {
        std::lock_guard<std::mutex> guard(lock);
        if (activity == kCFRunLoopAfterWaiting) {
            passStarted = uptime();
            passCpu = cpuTime();
        } else if (passStarted) {
            passes.add(passStarted);
            busy.values.push_back((cpuTime() - passCpu) * 1000);
            passStarted = 0;
        }
    };
    // First after waking and last before sleeping, so the pass includes the screen update.
    CFRunLoopObserverRef woke = CFRunLoopObserverCreateWithHandler(
        nullptr, kCFRunLoopAfterWaiting, true, LONG_MIN, observe);
    CFRunLoopObserverRef slept = CFRunLoopObserverCreateWithHandler(
        nullptr, kCFRunLoopBeforeWaiting, true, LONG_MAX, observe);
    CFRunLoopAddObserver(loop, woke, kCFRunLoopCommonModes);
    CFRunLoopAddObserver(loop, slept, kCFRunLoopCommonModes);
    CFRunLoopTimerRef timer = CFRunLoopTimerCreateWithHandler(
        nullptr, CFAbsoluteTimeGetCurrent() + .01, .01, 0, 0, ^(CFRunLoopTimerRef) {
            std::lock_guard<std::mutex> guard(lock);
            if (fired)
                lateness.add(fired + .01);
            fired = uptime();
        });
    CFRunLoopAddTimer(loop, timer, kCFRunLoopCommonModes);
}

static dispatch_source_t interrupts;
// Ctrl-C closes the window. This returns once the source is listening, so call it
// before the guest thread starts and ignore SIGINT's default until mac_run returns.
extern "C" void mac_watch() {
    @autoreleasepool {
        interrupts = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0,
                                            dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0));
        // Off the main queue: a window not yet opened must learn of it first.
        dispatch_source_set_event_handler(interrupts, ^{
            finish();
            dispatch_async(dispatch_get_main_queue(), ^{
                [window close];
            });
        });
        dispatch_semaphore_t listening = dispatch_semaphore_create(0);
        dispatch_source_set_registration_handler(interrupts, ^{
            dispatch_semaphore_signal(listening);
        });
        dispatch_resume(interrupts);
        dispatch_semaphore_wait(listening, DISPATCH_TIME_FOREVER);
    }
}
// Pump AppKit on the main thread until mac_quit.
extern "C" void mac_run(int timed) {
    @autoreleasepool {
        timing = timed;
        application();
        // Python's threads do not tell Cocoa that the process has more than one.
        [NSThread detachNewThreadWithBlock:^{
        }];
        [NSApp finishLaunching];
        if (timing)
            measure();
        while (!quitting) {
            @autoreleasepool {
                NSEvent *e = [NSApp nextEventMatchingMask:NSEventMaskAny
                                                untilDate:NSDate.distantFuture
                                                   inMode:NSDefaultRunLoopMode
                                                  dequeue:YES];
                if (e)
                    [NSApp sendEvent:e];
                [NSApp updateWindows];
            }
        }
        dispatch_source_cancel(interrupts);
        if (timing)
            report();
    }
}
// Called once the guest thread is done with the window.
extern "C" void mac_quit() {
    quitting = true;
    dispatch_async(dispatch_get_main_queue(), ^{
        [NSApp postEvent:[NSEvent otherEventWithType:NSEventTypeApplicationDefined
                                            location:NSZeroPoint
                                       modifierFlags:0
                                           timestamp:0
                                        windowNumber:0
                                             context:nil
                                             subtype:0
                                               data1:0
                                               data2:0]
                 atStart:NO];
    });
}
