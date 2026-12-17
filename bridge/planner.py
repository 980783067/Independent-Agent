"""Translate a user-entered goal into a validated local task using Hermes."""
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

from hermes_cli.config import load_config_readonly
from hermes_cli.runtime_provider import resolve_runtime_provider
from openai import APIConnectionError, APIStatusError, OpenAI

from task_plans import PlanError, model_plan

INSTRUCTIONS = """把用户要求的 PC-02 任务转成一个 JSON 对象。不要执行任务。
任务格式：
渲染已有 Blender 工程时，必须使用用户指定的工作区相对路径、起止帧及新 MP4 名，格式 {"kind":"media-run","action":"blender-render","filename":"clip.mp4","text":"{\\"engine\\":\\"eevee\\",\\"project\\":\\"codex-media/job-example/output/ramp.blend\\",\\"frame_start\\":1,\\"frame_end\\":60}"}。仅限 outbox/ 或 codex-media/job-…/output/ 内 30 FPS 工程，最多 241 帧，不得重新建模。
明确要求用 Blender 新建并渲染视频或动画时使用 {"kind":"media-run","action":"blender-render","filename":"demo.mp4","text":"场景JSON字符串"}。text 必须是转义后的 JSON 字符串，内部格式为 {"width":640,"height":360,"fps":24,"frames":24,"objects":[{"shape":"cube","color":"#25B6CD","spin":[0,0,90]}]}。允许根据描述设计场景、配色及未指定的参数，未指定文件名时用 blender-随机8位字母数字.mp4。形状仅 cube sphere torus cylinder cone plane。可选 engine 为 eevee、webgpu 或 cycles，快速预览优先 webgpu，高清动画优先 eevee，可选 camera,target 和各物体 location,end,scale,rotation,spin 均为三维数组，旋转和增量用度。帧数=秒数乘帧率。仅支持无声简单几何动画，不支持任意脚本。
{"kind":"calculator","left":123,"operator":"*","right":456}
{"kind":"calculator_to_textedit","left":123,"operator":"*","right":456,"output":"result.txt"}
{"kind":"textedit","filename":"daily.txt"}
{"kind":"list-files","area":"workspace"}
{"kind":"read-text","filename":"report.txt","area":"outbox"}
{"kind":"write-text","filename":"report.txt","text":"正文","area":"workspace"}
{"kind":"copy-file","filename":"report.txt","destination":"copy.txt","area":"workspace","destination_area":"outbox"}
{"kind":"install-software","filename":"Example.dmg"}
{"kind":"install-software","filename":"Example.zip","url":"https://example.com/Example.zip"}
{"kind":"install-software","package":"example","cask":true}
{"kind":"system-settings","action":"network-services"}
{"kind":"system-settings","action":"dns-get","service":"Wi-Fi"}
{"kind":"system-settings","action":"dns-set","service":"Wi-Fi","servers":["192.0.2.53"]}
{"kind":"system-settings","action":"dns-clear","service":"Wi-Fi"}
{"kind":"system-settings","action":"proxy-get","service":"Wi-Fi","protocol":"https"}
{"kind":"system-settings","action":"proxy-set","service":"Wi-Fi","protocol":"http","host":"proxy.example.com","port":8080}
{"kind":"system-settings","action":"proxy-state","service":"Wi-Fi","protocol":"https","enabled":false}
{"kind":"system-settings","action":"power-get"}
{"kind":"system-settings","action":"power-set","timer":"displaysleep","minutes":10}
{"kind":"cleanup-scan"}
{"kind":"cleanup-quarantine","candidate":"googlechrome.dmg","sha256":"<扫描回执中的完整哈希>"}
{"kind":"cleanup-restore","quarantine_id":"<扫描或隔离回执中的编号>"}
{"kind":"cleanup-maintenance","snapshot":"<扫描回执 maintenance.snapshot>"}
{"kind":"swift-compile","filename":"example.swift"}
{"kind":"metal"}
{"kind":"render-sample","filename":"preview.mp4"}
{"kind":"desktop"}
{"kind":"desktop-flow","flow":{"application":"com.apple.finder","steps":[{"action":"inspect"}]}}
{"kind":"tunnel-status"}
{"kind":"tunnel-restart"}
{"kind":"workflow","steps":[{"kind":"metal"},{"kind":"desktop"}]}
只在用户要求计算和保存时用 calculator_to_textedit。用户未指定 .txt 文件名时省略 output。
计算器支持整数的一次 + - * /，除法仅支持整除，操作数绝对值不超过 999999。
TextEdit 接受 inbox 中现有 .txt 文件，为副本添加处理标记。读取、创建、复制和列出文件限定在工作区。
area 与 destination_area 可省略（默认 workspace），也可为 inbox 或 outbox。
只有用户要求实际安装软件且给出安装包文件名、下载地址或明确的 Homebrew 包名时，才生成 install-software。下载链接使用 HTTPS，filename 可来自链接末尾的 .zip、.dmg 或 .pkg 文件名。只有用户明确要求系统范围安装时才加 scope=system。不要编造链接或包名。
系统设置的修改仅在用户明确要求且给出必要参数时执行。网络操作需要准确的网络服务名称和（代理操作时）协议。用 power-get 查询睡眠设置；power-set 的 timer 可为 displaysleep（显示器）、sleep（电脑）或 disksleep（磁盘），minutes 为 0 时表示停用相应的自动计时器。
swift-compile 只编译工作区现有文件，不运行编译产物。render-sample 只渲染本机 H.264 验收样片。
文件清理先用 cleanup-scan。只有用户明确指定要隔离的候选文件并提供扫描中的 SHA-256 时，才使用 cleanup-quarantine。只有用户指定要恢复的隔离编号时，才使用 cleanup-restore。
用户要求实际清理缓存或临时目录时，可用扫描回执的 maintenance.snapshot 提交 cleanup-maintenance。没有快照时先扫描。
desktop 只诊断本机辅助功能和录屏权限。桌面控制限定在计算器、访达（只读检查）。
仅在用户明确要求重启 Command Hub 或通用代码执行隧道时生成 tunnel-restart。查询该隧道用 tunnel-status。
工作流按顺序执行 1 至 8 个合法步骤，不允许嵌套。整个要求无法满足时输出 {"kind":"unsupported"}。
不要编造文件名、数值或其他参数；不要丢掉用户要求的步骤。不输出代码、命令、Markdown 或说明。
"""


def format_rejected(error):
    if error.status_code not in (400, 422):
        return False
    detail = str(error).lower()
    return any(field in detail for field in ("response_format", "response format", "json_schema", "json_object")) and any(
        word in detail for word in ("unsupported", "unknown", "not support", "unavailable", "invalid")
    )


def generate_plan(client, model, goal, *, subq=False):
    system = {"role": "system", "content": INSTRUCTIONS}
    messages = [{"role": "user", "content": goal}]
    transport_system = system
    response_format = {"type": "json_object"}
    reasoning = {}
    budgets = (1600, 4000)
    if subq:
        transport_system = {
            "role": "system",
            "content": INSTRUCTIONS + "将该任务对象序列化到输出对象的 plan_json 字符串字段中。",
        }
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "independent_agent_plan",
                "strict": True,
                "schema": {
                    "type": "object", "properties": {"plan_json": {"type": "string"}},
                    "required": ["plan_json"], "additionalProperties": False,
                },
            },
        }
        reasoning = {"reasoning_effort": "low"}
        budgets = (16_384, 20_480)

    error = None
    for attempt, budget in enumerate(budgets):
        try:
            arguments = {"model": model, "max_tokens": budget, **reasoning}
            try:
                active_system = transport_system if response_format else system
                response = client.chat.completions.create(
                    **arguments, messages=[active_system, *messages],
                    **({"response_format": response_format} if response_format else {}),
                )
            except APIStatusError as exc:
                if not response_format or not format_rejected(exc):
                    raise
                response_format = None
                response = client.chat.completions.create(**arguments, messages=[system, *messages])
            if not response.choices:
                raise PlanError("Hermes 回复未包含候选结果")
            choice = response.choices[0]
            if choice.finish_reason == "length":
                raise PlanError("Hermes 计划被截断")
            if choice.finish_reason in ("content_filter", "tool_calls") or getattr(choice.message, "refusal", None):
                raise PlanError("Hermes 未提供可运行的任务计划")
            content = choice.message.content
            if isinstance(content, list):
                content = [part.model_dump() if hasattr(part, "model_dump") else part for part in content]
            return model_plan(content)
        except (PlanError, APIConnectionError) as exc:
            error = exc
            if attempt == 0:
                messages.append({"role": "user", "content": "重新生成同一要求的计划，返回一个完整、合法的 JSON 对象。"})
    if isinstance(error, PlanError):
        raise error
    raise PlanError("Hermes 的模型连接两次未完成")


def main():
    goal, destination = map(Path, sys.argv[1:])
    config = load_config_readonly().get("model", {})
    alias = config.get("default") or config.get("model")
    if not alias:
        raise PlanError("Hermes 未配置默认模型")
    runtime = resolve_runtime_provider(requested=config.get("provider"), target_model=alias)
    url, token = runtime.get("base_url"), runtime.get("api_key")
    if not url or urlsplit(url).scheme != "https" or not token:
        raise PlanError("Hermes 缺少 HTTPS 推理地址或授权")
    if runtime.get("api_mode") not in (None, "chat_completions"):
        raise PlanError("Hermes 模型未提供 Chat Completions 接口")
    with OpenAI(base_url=url, api_key=token, timeout=17, max_retries=0) as client:
        plan = generate_plan(client, runtime.get("model") or alias, goal.read_text(encoding="utf-8"),
                             subq=urlsplit(url).hostname == "api.subq.ai")
    with destination.open("x", encoding="utf-8") as output:
        json.dump(plan, output, ensure_ascii=False)


if __name__ == "__main__":
    try:
        main()
    except PlanError as error:
        sys.exit(f"Hermes 计划无法执行：{error}")
    except Exception as error:
        # SDK exceptions may embed headers and request bodies.
        sys.exit(f"Hermes 请求失败（{type(error).__name__}）")
