# llama.cpp model setup

The local model is Qwen4-35B-A3B, as the 35.2 GB UD-Q4_K_M quant from
[Unsloth's Qwen4 GGUF repository](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF). Download both files
from the `UD-Q4_K_M` folder and keep their names, because llama.cpp finds the second file from the name of the
first.

- `Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf` holds the model.
- `Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf` holds the 11.5 GB n-gram table.

The model runs with an NVIDIA GPU, on the CPU only, or on a Mac. These speeds and memory use come from a
5,000-token prompt with a 131,072-token context:

| Setup | Prompt processing | Generation | RAM |
| --- | --- | --- | --- |
| NVIDIA GPU with 8 GB of VRAM | 240 tokens/s | 31 tokens/s | 15 GB |
| CPU only, 6 threads | 56 tokens/s | 11 tokens/s | 21 GB |

## Add the model on Windows and Linux

1. Put both files in this folder.
2. From the root folder, copy the files into the Docker volume `llama-models`:

   ```sh
   docker run --rm -v ./llama:/src:ro -v llama-models:/dst alpine sh -c "cp /src/Qwen4-*.gguf /dst/"
   ```

3. Optional: delete the files from this folder to free the disk space.

The [quick start](../README.md#quick-start) gives the command that starts the server. With an NVIDIA GPU on
Linux, Docker also needs the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).
Docker Desktop on Windows has GPU support built in.

### Why the model goes in a Docker volume

Most models load into RAM once, so it doesn't matter where their files are. Qwen4 keeps its n-gram table on
the disk and reads rows from it for every token, in many small random reads.

On Windows, Docker runs in a Linux VM. The container reads a folder on a Windows drive through a file share,
and each small read is slow. A Docker volume is on the VM's own disk, so the reads are fast. With the model in
`llama/` on a Windows drive, prompt processing drops to 3-4 tokens/s and generation to 6-16 tokens/s. On
Linux, both are fast. The volume works the same way on every system, so this guide uses it everywhere.

## Run the model on macOS

Docker on macOS can't use the Apple GPU, so run llama.cpp outside Docker with Metal:

1. Install llama.cpp with [Homebrew](https://brew.sh/). Qwen4 needs a version from 2026-12-03 or later.

   ```sh
   brew install llama.cpp
   ```

2. Put both model files in this folder and start the server from the root folder:

   ```sh
   llama-server -m llama/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf --alias Qwen4-35B-A3B \
     --ctx-size 131072 --jinja --reasoning off \
     --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0 --port 8080
   ```

3. Add this line to the root `.env`, so the agent in Docker uses the server on your Mac:

   ```sh
   LOCAL_MODEL_BASE_URL=http://host.docker.internal:8080/v1
   ```

   If you give `llama-server` a different `--alias`, also set the same name in the root `.env`:

   ```sh
   LLAMA_MODEL_NAME=Qwen4-35B-A3B
   ```

4. Start the agent with `docker compose up`, without `--profile local`. That profile starts the CUDA llama.cpp
   container, which doesn't run on a Mac.

On a Mac, the files can stay in this folder, because llama.cpp reads them straight from the disk. You can use
the same steps on Windows to run llama.cpp outside Docker, for example with an AMD or Intel GPU.

On Linux, `host.docker.internal` points to the Docker bridge (usually `172.17.0.1`), not to `127.0.0.1`.
`llama-server` listens only on `127.0.0.1` by default, so add `--host 0.0.0.0` to the command in step 2. This
also lets other computers on the network connect to port 8080, so block the port in your firewall, or use
`--host 172.17.0.1` instead. If your firewall blocks connections from Docker containers, allow port 8080 from the
Docker network.

## Use a different model

To use a different model in Docker, put its GGUF file in this folder and set these values in the root `.env`.
The example is Qwen3.6-35B-A3B.

```sh
LLAMA_MODEL_PATH=/proj/llms/Qwen3.6-35B-A3B-IQ4_XS-4.19bpw.gguf
LLAMA_MODEL_NAME=Qwen3.6-35B-A3B
LLAMA_LOAD_MODE=mlock
```

`LLAMA_MODEL_NAME` is the name that the agent asks for. Use `mlock` for a model without an n-gram table, so
the whole model stays in RAM. For a model in more than one file, give the path of the first file. Then restart
the stack.

The comments in [`compose.yaml`](../compose.yaml) explain the other server settings.
