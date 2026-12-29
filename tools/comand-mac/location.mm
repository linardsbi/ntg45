// The system Python executable has no location usage description. Keep Core
// Location in its own application bundle and pass fixes over a private pipe.
#import <CoreLocation/CoreLocation.h>
#import <Foundation/Foundation.h>
#include <sys/stat.h>
#include <unistd.h>

@interface CompassReceiver : NSObject <CLLocationManagerDelegate>
- (void)locationManager:(nullable CLLocationManager *)manager
     didUpdateLocations:(NSArray<CLLocation *> *)fixes;
@end

@implementation CompassReceiver
- (void)locationManagerDidChangeAuthorization:(CLLocationManager *)manager {
    switch (manager.authorizationStatus) {
    case kCLAuthorizationStatusNotDetermined:
        [manager requestWhenInUseAuthorization];
        break;
    case kCLAuthorizationStatusAuthorized:
        [manager startUpdatingLocation];
        if ([CLLocationManager headingAvailable]) [manager startUpdatingHeading];
        break;
    case kCLAuthorizationStatusDenied:
    case kCLAuthorizationStatusRestricted:
        [manager stopUpdatingLocation];
        puts("denied");
        break;
    default:
        puts("unavailable");
    }
}

- (void)locationManager:(CLLocationManager *)manager didUpdateHeading:(CLHeading *)heading {
    printf("heading %.3f %.3f %.3f %.3f\n", heading.timestamp.timeIntervalSince1970,
           heading.trueHeading, heading.magneticHeading, heading.headingAccuracy);
}

- (void)locationManager:(nullable CLLocationManager *)manager
     didUpdateLocations:(NSArray<CLLocation *> *)fixes {
    for (CLLocation *fix in fixes) {
        printf("fix %.3f %.10f %.10f %.3f %.3f %.3f %.3f %.3f\n",
               fix.timestamp.timeIntervalSince1970, fix.coordinate.latitude, fix.coordinate.longitude,
               fix.horizontalAccuracy, fix.altitude, fix.verticalAccuracy, fix.course, fix.speed);
    }
}

- (void)locationManager:(CLLocationManager *)manager didFailWithError:(NSError *)error {
    if (error.code == kCLErrorDenied) {
        [manager stopUpdatingLocation];
        puts("denied");
    } else {
        puts(error.code == kCLErrorLocationUnknown ? "waiting" : "unavailable");
    }
}
@end

static bool isPipe(int fd) {
    struct stat s;
    return fstat(fd, &s) == 0 && S_ISFIFO(s.st_mode);
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (!isPipe(STDIN_FILENO) || !isPipe(STDOUT_FILENO)) return 1;
        NSDictionary *info = NSBundle.mainBundle.infoDictionary;
        if (!info[@"NSLocationUsageDescription"] || !info[@"NSLocationWhenInUseUsageDescription"])
            return 1;
        setvbuf(stdout, nullptr, _IOLBF, 0);
        // CLLocationManager only holds a weak reference to its delegate.
        __attribute__((objc_precise_lifetime)) CompassReceiver *receiver = [CompassReceiver new];
        CLLocationManager *manager = nil;
        if (argc == 2 && !strcmp(argv[1], "--test")) {
            // Exercise the same native callback and pipe without a location manager.
            CLLocation *sample = [[CLLocation alloc]
                initWithCoordinate:CLLocationCoordinate2DMake(-33.5, 151.25) altitude:77
                horizontalAccuracy:4 verticalAccuracy:-1 course:180 speed:0
                timestamp:[NSDate dateWithTimeIntervalSince1970:100]];
            [receiver locationManager:nil didUpdateLocations:@[sample]];
        } else if (argc == 1) {
            manager = [CLLocationManager new];
            manager.desiredAccuracy = kCLLocationAccuracyBest;
            manager.delegate = receiver;
        } else {
            return 1;
        }
        // EOF also arrives if the emulator exits unexpectedly.
        auto parent = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, STDIN_FILENO, 0,
                                             dispatch_get_main_queue());
        dispatch_source_set_event_handler(parent, ^{
            char c;
            if (read(STDIN_FILENO, &c, 1) == 0) CFRunLoopStop(CFRunLoopGetMain());
        });
        dispatch_resume(parent);
        CFRunLoopRun();
        dispatch_source_cancel(parent);
        [manager stopUpdatingLocation];
    }
    return 0;
}
