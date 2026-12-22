fn main() -> Result<(), Box<dyn std::error::Error>> {
    // A vendored protoc, so building needs no system protobuf-compiler.
    // SAFETY: build scripts are single-threaded at this point.
    unsafe { std::env::set_var("PROTOC", protoc_bin_vendored::protoc_bin_path()?) };
    println!("cargo:rerun-if-changed=proto");
    // ember-server's Wake service, which this plugin only calls.
    tonic_prost_build::configure()
        .build_server(false)
        .compile_protos(&["proto/ember_wake.proto"], &["proto"])?;
    Ok(())
}
