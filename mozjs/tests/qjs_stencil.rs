/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

//! QuickJS shim: compiling a script or a module to a stencil with a `JSContext`, and the errors
//! that the stencil APIs leave in it.

use std::ptr::{self, NonNull};
use std::sync::OnceLock;

use mozjs::context::JSContext;
use mozjs::conversions::jsstr_to_string;
use mozjs::jsapi::{self, OnNewGlobalHookOption};
use mozjs::jsval::{JSVal, UndefinedValue};
use mozjs::rooted;
use mozjs::rust::wrappers2::{
    CompileGlobalScriptToStencil, CompileGlobalScriptToStencil1, CompileModuleScriptToStencil,
    CompileModuleScriptToStencil1, FinishCollectingDelazifications, InstantiateGlobalStencil,
    JS_ClearPendingException, JS_GetPendingException, JS_NewGlobalObject, JS_SetProperty,
};
use mozjs::rust::{
    evaluate_script, transform_str_to_source_text, transform_u16_to_source_text,
    CompileOptionsWrapper, HandleObject as SafeHandleObject, JSEngine, JSEngineHandle,
    OwningCompileOptionsWrapper, RealmOptions, Runtime, SIMPLE_GLOBAL_CLASS,
};

fn engine() -> JSEngineHandle {
    static ENGINE: OnceLock<JSEngineHandle> = OnceLock::new();
    ENGINE
        .get_or_init(|| {
            let engine = JSEngine::init().unwrap();
            let handle = engine.handle();
            std::mem::forget(engine);
            handle
        })
        .clone()
}

/// Runs `f` in a new global's realm (and runtime).
fn with_global(f: impl FnOnce(&mut JSContext, SafeHandleObject)) {
    let mut runtime = Runtime::new(engine());
    let cx = runtime.cx();
    unsafe {
        rooted!(&in(cx) let global = JS_NewGlobalObject(
            cx,
            &SIMPLE_GLOBAL_CLASS,
            ptr::null_mut(),
            OnNewGlobalHookOption::FireOnNewGlobalHook,
            &*RealmOptions::default(),
        ));
        let mut realm = mozjs::realm::AutoRealm::new_from_handle(cx, global.handle());
        f(&mut *realm, global.handle());
    }
}

fn eval(cx: &mut JSContext, global: SafeHandleObject, source: &str) -> JSVal {
    rooted!(&in(cx) let mut rval = UndefinedValue());
    let options = CompileOptionsWrapper::new(cx, c"test.js".to_owned(), 1);
    evaluate_script(cx, global, source, rval.handle_mut(), options).unwrap();
    rval.get()
}

/// Takes the pending exception, which has to be a `SyntaxError` that `file.js` reports in `line`,
/// as SpiderMonkey's compilation does. Returns `ok` if it is, and its description otherwise.
fn check_pending_error(cx: &mut JSContext, global: SafeHandleObject, line: i32) -> String {
    unsafe {
        rooted!(&in(cx) let mut exception = UndefinedValue());
        assert!(
            JS_GetPendingException(cx, exception.handle_mut()),
            "no exception is pending"
        );
        JS_ClearPendingException(cx);
        assert!(JS_SetProperty(
            cx,
            global,
            c"error".as_ptr(),
            exception.handle()
        ));
        let check = format!(
            "error instanceof SyntaxError && error.fileName === 'file.js' &&
             error.lineNumber === {line}
             ? 'ok' : `${{String(error)}} at ${{error.fileName}}:${{error.lineNumber}}`"
        );
        let result = eval(cx, global, &check);
        jsstr_to_string(cx, NonNull::new(result.to_string()).unwrap())
    }
}

#[test]
fn a_failed_compilation_with_a_context_reports_where_the_error_is() {
    with_global(|cx, global| unsafe {
        let options = CompileOptionsWrapper::new(cx, c"file.js".to_owned(), 1);
        let source = "\n\nlet x = ;";
        let utf16 = |s: &str| s.encode_utf16().collect::<Vec<u16>>();

        // SpiderMonkey reports this error in line 3 of `file.js`.
        let stencil = CompileGlobalScriptToStencil(
            cx,
            options.ptr,
            &mut transform_str_to_source_text(source),
        )
        .mRawPtr;
        assert!(stencil.is_null(), "a script");
        assert_eq!(check_pending_error(cx, global, 3), "ok", "UTF-8 script");

        let text = utf16(source);
        let stencil = CompileGlobalScriptToStencil1(
            cx,
            options.ptr,
            &mut transform_u16_to_source_text(&text),
        )
        .mRawPtr;
        assert!(stencil.is_null(), "a UTF-16 script");
        assert_eq!(check_pending_error(cx, global, 3), "ok", "UTF-16 script");

        let stencil = CompileModuleScriptToStencil(
            cx,
            options.ptr,
            &mut transform_str_to_source_text(source),
        )
        .mRawPtr;
        assert!(stencil.is_null(), "a module");
        assert_eq!(check_pending_error(cx, global, 3), "ok", "UTF-8 module");

        let text = utf16(source);
        let stencil = CompileModuleScriptToStencil1(
            cx,
            options.ptr,
            &mut transform_u16_to_source_text(&text),
        )
        .mRawPtr;
        assert!(stencil.is_null(), "a UTF-16 module");
        assert_eq!(check_pending_error(cx, global, 3), "ok", "UTF-16 module");

        // The source is compiled again as the same kind of code: `export` is a syntax error in a
        // script only.
        let source = "export const a = 1;";
        let stencil = CompileGlobalScriptToStencil(
            cx,
            options.ptr,
            &mut transform_str_to_source_text(source),
        )
        .mRawPtr;
        assert!(stencil.is_null(), "`export` in a script");
        assert_eq!(
            check_pending_error(cx, global, 1),
            "ok",
            "`export` in a script"
        );
        let stencil = CompileModuleScriptToStencil(
            cx,
            options.ptr,
            &mut transform_str_to_source_text(source),
        )
        .mRawPtr;
        assert!(!stencil.is_null(), "`export` in a module");
        jsapi::StencilRelease(stencil);
    });
}

/// `FinishCollectingDelazifications` without a `Start` throws an `Error`. Its `message` is not
/// enumerable, as it is not on the errors QuickJS and SpiderMonkey throw (`Object.keys(e)` is
/// `[]`).
#[test]
fn finishing_a_collection_that_was_not_started_throws_an_error() {
    with_global(|cx, global| unsafe {
        let options = CompileOptionsWrapper::new(cx, c"file.js".to_owned(), 1);
        let stencil =
            CompileGlobalScriptToStencil(cx, options.ptr, &mut transform_str_to_source_text("1"))
                .mRawPtr;
        assert!(!stencil.is_null());
        let fc = mozjs::offthread::FrontendContext::new();
        let owning = OwningCompileOptionsWrapper::new_for_fc(&fc, options.ptr);
        let instantiate_options = (&owning).into();
        let script = InstantiateGlobalStencil(cx, &instantiate_options, stencil, ptr::null_mut());
        assert!(!script.is_null());
        jsapi::StencilRelease(stencil);
        rooted!(&in(cx) let script = script);

        let mut finished: *mut jsapi::Stencil = ptr::null_mut();
        assert!(!FinishCollectingDelazifications(
            cx,
            script.handle(),
            &mut finished
        ));
        assert!(finished.is_null());

        rooted!(&in(cx) let mut exception = UndefinedValue());
        assert!(JS_GetPendingException(cx, exception.handle_mut()));
        JS_ClearPendingException(cx);
        assert!(JS_SetProperty(
            cx,
            global,
            c"error".as_ptr(),
            exception.handle()
        ));
        let described = eval(
            cx,
            global,
            "error.name + '|' + error.message + '|' + Object.keys(error).join()",
        );
        assert_eq!(
            jsstr_to_string(cx, NonNull::new(described.to_string()).unwrap()),
            "Error|Not collecting delazifications|"
        );
    });
}
