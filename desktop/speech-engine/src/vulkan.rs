//! Probe once before ggml registers Vulkan. Some Windows drivers repeatedly
//! return VK_INCOMPLETE with zero devices. Never retry that enumeration here.
//! Vulkan ABI and enumeration adapted from Christopher Langton (MIT, see NOTICE).
#[cfg(all(target_os = "windows", target_arch = "x86_64"))]
pub fn configure() {
    let cpu = std::env::var("JARD_SPEECH_BACKEND").is_ok_and(|v| v.eq_ignore_ascii_case("cpu"));
    if !cpu
        && std::env::var_os("GGML_DISABLE_VULKAN").is_none()
        && matches!(physical_device_count(), Ok(1..))
    {
        return;
    }
    unsafe extern "C" {
        fn _putenv_s(name: *const std::ffi::c_char, value: *const std::ffi::c_char) -> i32;
    }
    // SAFETY: called from synchronous main before creating any threads.
    // Windows and the C runtime keep separate copies of the environment.
    unsafe {
        std::env::set_var("GGML_DISABLE_VULKAN", "1");
        _putenv_s(c"GGML_DISABLE_VULKAN".as_ptr(), c"1".as_ptr());
    }
}

#[cfg(all(target_os = "windows", target_arch = "x86_64"))]
fn physical_device_count() -> Result<u32, i32> {
    use std::ffi::{c_char, c_void};
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn LoadLibraryExW(name: *const u16, file: *mut c_void, flags: u32) -> *mut c_void;
        fn GetProcAddress(
            module: *mut c_void,
            name: *const c_char,
        ) -> Option<unsafe extern "system" fn() -> isize>;
    }

    /// `VK_ERROR_INITIALIZATION_FAILED`, for a loader without the functions.
    const UNAVAILABLE: i32 = -3;
    /// `VK_API_VERSION_1_2`, the version ggml asks for.
    const API_VERSION_1_2: u32 = (1 << 22) | (2 << 12);

    #[repr(C)]
    struct ApplicationInfo {
        s_type: i32,
        p_next: *const c_void,
        application_name: *const c_char,
        application_version: u32,
        engine_name: *const c_char,
        engine_version: u32,
        api_version: u32,
    }
    #[repr(C)]
    struct InstanceCreateInfo {
        s_type: i32,
        p_next: *const c_void,
        flags: u32,
        application_info: *const ApplicationInfo,
        enabled_layer_count: u32,
        enabled_layer_names: *const *const c_char,
        enabled_extension_count: u32,
        enabled_extension_names: *const *const c_char,
    }
    type Instance = *mut c_void;
    type CreateInstance =
        unsafe extern "system" fn(*const InstanceCreateInfo, *const c_void, *mut Instance) -> i32;
    type EnumeratePhysicalDevices =
        unsafe extern "system" fn(Instance, *mut u32, *mut *mut c_void) -> i32;
    type DestroyInstance = unsafe extern "system" fn(Instance, *const c_void);

    let name: Vec<u16> = "vulkan-1.dll\0".encode_utf16().collect();
    // SAFETY: a NUL-terminated name, restricted to System32. Retain the
    // loader for the process lifetime as ggml may use it after the probe.
    let module = unsafe { LoadLibraryExW(name.as_ptr(), std::ptr::null_mut(), 0x00000800) };
    if module.is_null() {
        return Err(UNAVAILABLE);
    }
    // SAFETY: a loaded module and NUL-terminated names.
    let (create, enumerate, destroy) = unsafe {
        (
            GetProcAddress(module, c"vkCreateInstance".as_ptr().cast()),
            GetProcAddress(module, c"vkEnumeratePhysicalDevices".as_ptr().cast()),
            GetProcAddress(module, c"vkDestroyInstance".as_ptr().cast()),
        )
    };
    let (Some(create), Some(enumerate), Some(destroy)) = (create, enumerate, destroy) else {
        return Err(UNAVAILABLE);
    };
    // SAFETY: the loader's exports with Vulkan's signatures for these names.
    let create: CreateInstance = unsafe { std::mem::transmute(create) };
    // SAFETY: as above.
    let enumerate: EnumeratePhysicalDevices = unsafe { std::mem::transmute(enumerate) };
    // SAFETY: as above.
    let destroy: DestroyInstance = unsafe { std::mem::transmute(destroy) };
    let application = ApplicationInfo {
        s_type: 0, // VK_STRUCTURE_TYPE_APPLICATION_INFO
        p_next: std::ptr::null(),
        application_name: c"Jaro".as_ptr(),
        application_version: 0,
        engine_name: std::ptr::null(),
        engine_version: 0,
        api_version: API_VERSION_1_2,
    };
    let info = InstanceCreateInfo {
        s_type: 1, // VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO
        p_next: std::ptr::null(),
        flags: 0,
        application_info: &application,
        enabled_layer_count: 0,
        enabled_layer_names: std::ptr::null(),
        enabled_extension_count: 0,
        enabled_extension_names: std::ptr::null(),
    };
    let mut instance: Instance = std::ptr::null_mut();
    // SAFETY: valid create info that outlives the call, no allocator, and
    // one handle to write.
    let created = unsafe { create(&info, std::ptr::null(), &mut instance) };
    if created != 0 || instance.is_null() {
        return Err(if created != 0 { created } else { UNAVAILABLE });
    }
    let listed = list_physical_devices(instance, enumerate);
    // SAFETY: the instance this probe created, destroyed once.
    unsafe { destroy(instance, std::ptr::null()) };
    listed
}

/// Lists `instance`'s GPUs the way ggml does: a count, then the devices into
/// an array that size. Either call answering anything but `VK_SUCCESS`, or a
/// count of 0 from the second, would keep ggml retrying (#4173).
fn list_physical_devices(
    instance: *mut std::ffi::c_void,
    enumerate: unsafe extern "system" fn(
        *mut std::ffi::c_void,
        *mut u32,
        *mut *mut std::ffi::c_void,
    ) -> i32,
) -> Result<u32, i32> {
    /// `VK_ERROR_INITIALIZATION_FAILED`, for a count no driver could mean.
    const IMPLAUSIBLE: i32 = -3;
    /// More GPUs than any machine Jaro runs on.
    const MAX_DEVICES: u32 = 1024;
    let mut count = 0u32;
    // SAFETY: a live instance; a null array asks for the count alone.
    let listed = unsafe { enumerate(instance, &mut count, std::ptr::null_mut()) };
    if listed != 0 {
        return Err(listed);
    }
    if count == 0 {
        return Ok(0);
    }
    if count > MAX_DEVICES {
        return Err(IMPLAUSIBLE);
    }
    let mut devices = [std::ptr::null_mut(); MAX_DEVICES as usize];
    // SAFETY: a live instance and an array of `count` handles to fill.
    let listed = unsafe { enumerate(instance, &mut count, devices.as_mut_ptr()) };
    if listed != 0 { Err(listed) } else { Ok(count) }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::c_void;
    unsafe extern "system" fn fake<const N: u32, const STATE: i32>(
        _: *mut c_void,
        count: *mut u32,
        devices: *mut *mut c_void,
    ) -> i32 {
        // SAFETY: both probe calls pass a writable count.
        unsafe {
            *count = N;
        }
        if devices.is_null() && N != 0 {
            0
        } else {
            STATE
        }
    }
    #[test]
    fn incomplete_empty_and_malformed_device_lists_do_not_retry() {
        let instance = std::ptr::null_mut();
        assert_eq!(list_physical_devices(instance, fake::<0, 5>), Err(5));
        assert_eq!(list_physical_devices(instance, fake::<1, 5>), Err(5));
        assert_eq!(list_physical_devices(instance, fake::<0, 0>), Ok(0));
        assert!(list_physical_devices(instance, fake::<65535, 0>).is_err());
        assert_eq!(list_physical_devices(instance, fake::<2, 0>), Ok(2));
    }
}
