//! Explicitly unavailable Android image-reader backend.
//!
//! Roblox 2.745.1142 imports these symbols before using any video feature.
//! Desktop Linux does not provide an Android BufferQueue producer here. Reject
//! creation with the NDK's error contract instead of failing the entire ELF
//! load or inventing a working image reader. This does not implement video.
//!
//! Signatures and status values: AOSP NdkImageReader.h, NdkImage.h and
//! NdkMediaError.h. Non-null handles cannot originate from this backend; a
//! lifetime operation on one is a diagnosed ownership error, not a no-op.

use std::ffi::c_void;
use std::sync::Once;

const INVALID_PARAMETER: i32 = -10004;
const UNSUPPORTED: i32 = -10002;
const INVALID_OBJECT: i32 = -10003;

fn unavailable() {
    static ONCE: Once = Once::new();
    ONCE.call_once(|| {
        eprintln!("[image-reader] Android image buffers are unavailable; video paths needing them return AMEDIA_ERROR_UNSUPPORTED");
    });
}

unsafe extern "C" fn reader_new(
    width: i32,
    height: i32,
    _format: i32,
    _usage: u64,
    max_images: i32,
    output: *mut *mut c_void,
) -> i32 {
    if output.is_null() { return INVALID_PARAMETER; }
    // SAFETY: the NDK caller supplies one writable output pointer.
    unsafe { output.write(std::ptr::null_mut()) };
    if width <= 0 || height <= 0 || max_images <= 0 { return INVALID_PARAMETER; }
    unavailable();
    UNSUPPORTED
}

unsafe extern "C" fn reader_window(reader: *mut c_void, output: *mut *mut c_void) -> i32 {
    if output.is_null() { return INVALID_PARAMETER; }
    // SAFETY: the NDK caller supplies one writable output pointer.
    unsafe { output.write(std::ptr::null_mut()) };
    if reader.is_null() { INVALID_PARAMETER } else { INVALID_OBJECT }
}

unsafe extern "C" fn reader_next(reader: *mut c_void, output: *mut *mut c_void) -> i32 {
    // SAFETY: both arguments have the same opaque-input/output contract.
    unsafe { reader_window(reader, output) }
}

unsafe extern "C" fn image_buffer(image: *const c_void, output: *mut *mut c_void) -> i32 {
    // SAFETY: no input handle is dereferenced or retained.
    unsafe { reader_window(image.cast_mut(), output) }
}

unsafe extern "C" fn image_timestamp(image: *const c_void, output: *mut i64) -> i32 {
    if output.is_null() { return INVALID_PARAMETER; }
    // SAFETY: the NDK caller supplies one writable timestamp slot.
    unsafe { output.write(0) };
    if image.is_null() { INVALID_PARAMETER } else { INVALID_OBJECT }
}

fn invalid_handle(name: &str, handle: *const c_void) {
    if !handle.is_null() {
        eprintln!("[image-reader] {name} received a non-null handle from an unavailable backend");
        std::process::abort();
    }
}

extern "C" fn reader_delete(reader: *mut c_void) {
    invalid_handle("AImageReader_delete", reader);
}
extern "C" fn image_delete(image: *mut c_void) {
    invalid_handle("AImage_delete", image);
}
extern "C" fn buffer_acquire(buffer: *mut c_void) {
    invalid_handle("AHardwareBuffer_acquire", buffer);
}
extern "C" fn buffer_release(buffer: *mut c_void) {
    invalid_handle("AHardwareBuffer_release", buffer);
}

pub fn overrides() -> Vec<(&'static str, *mut c_void)> {
    vec![
        ("AImageReader_newWithUsage", reader_new as *mut c_void),
        ("AImageReader_getWindow", reader_window as *mut c_void),
        ("AImageReader_acquireNextImage", reader_next as *mut c_void),
        ("AImageReader_delete", reader_delete as *mut c_void),
        ("AImage_getHardwareBuffer", image_buffer as *mut c_void),
        ("AImage_getTimestamp", image_timestamp as *mut c_void),
        ("AImage_delete", image_delete as *mut c_void),
        ("AHardwareBuffer_acquire", buffer_acquire as *mut c_void),
        ("AHardwareBuffer_release", buffer_release as *mut c_void),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn creation_never_fabricates_a_reader() {
        let mut output = std::ptr::dangling_mut::<c_void>();
        // SAFETY: output refers to a local pointer slot.
        assert_eq!(unsafe { reader_new(640, 480, 0x22, 0x100, 3, &mut output) }, UNSUPPORTED);
        assert!(output.is_null());
        assert_eq!(unsafe { reader_new(0, 480, 0x22, 0x100, 3, &mut output) }, INVALID_PARAMETER);
        assert_eq!(unsafe { reader_new(640, 480, 0x22, 0x100, 3, std::ptr::null_mut()) }, INVALID_PARAMETER);
    }

    #[test]
    fn getters_clear_outputs_and_report_failure() {
        let mut output = std::ptr::dangling_mut::<c_void>();
        let mut timestamp = 123i64;
        // SAFETY: outputs are local slots and null handles are never dereferenced.
        unsafe {
            assert_eq!(reader_window(std::ptr::null_mut(), &mut output), INVALID_PARAMETER);
            assert!(output.is_null());
            assert_eq!(reader_next(std::ptr::null_mut(), &mut output), INVALID_PARAMETER);
            assert_eq!(image_buffer(std::ptr::null(), &mut output), INVALID_PARAMETER);
            assert_eq!(image_timestamp(std::ptr::null(), &mut timestamp), INVALID_PARAMETER);
        }
        assert_eq!(timestamp, 0);
        reader_delete(std::ptr::null_mut());
        image_delete(std::ptr::null_mut());
        buffer_acquire(std::ptr::null_mut());
        buffer_release(std::ptr::null_mut());
    }
}
