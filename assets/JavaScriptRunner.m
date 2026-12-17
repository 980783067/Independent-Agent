#import <Foundation/Foundation.h>
#import <JavaScriptCore/JavaScriptCore.h>

static int fail(NSString *message) {
    NSString *line = [message substringToIndex:MIN(message.length, 2000)];
    fprintf(stderr, "%s\n", line.UTF8String ?: "JavaScript execution failed");
    return 1;
}

int main(void) {
    @autoreleasepool {
        NSData *sourceData = [[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
        NSString *source = [[NSString alloc] initWithData:sourceData encoding:NSUTF8StringEncoding];
        JSContext *context = [JSContext new];
        if (sourceData.length > 16384 || !source || !context) {
            return fail(@"无法初始化 JavaScript 或读取源码");
        }

        JSValue *finish = [context evaluateScript:
            @"(() => {"
             "    const stringify = JSON.stringify;"
             "    const parse = JSON.parse;"
             "    const asString = String;"
             "    const push = Function.call.bind(Array.prototype.push);"
             "    const slice = Function.call.bind(String.prototype.slice);"
             "    const logs = [];"
             "    const log = (...values) => {"
             "        if (logs.length >= 16) return;"
             "        let line = '';"
             "        for (const value of values) {"
             "            if (line.length > 0) line += ' ';"
             "            line += slice(asString(value), 0, 256 - line.length);"
             "            if (line.length >= 256) break;"
             "        }"
             "        push(logs, line);"
             "    };"
             "    Object.defineProperty(globalThis, 'console', {value: Object.freeze({log, warn: log, error: log})});"
             "    return (value) => {"
             "        const encoded = stringify(value);"
             "        if (encoded && encoded.length > 8192) throw new RangeError('JavaScript 返回值超过大小限制');"
             "        return stringify({__proto__: null, value: encoded === undefined ? null : parse(encoded), logs});"
             "    };"
             "})()"];
        if (context.exception || !finish) {
            return fail(@"无法初始化 JavaScript 上下文");
        }

        JSValue *result = [context evaluateScript:source withSourceURL:[NSURL URLWithString:@"pc02:task.js"]];
        if (context.exception) {
            return fail([context.exception toString] ?: @"JavaScript 执行失败");
        }
        JSValue *encoded = [finish callWithArguments:@[result]];
        if (context.exception || !encoded) {
            return fail([context.exception toString] ?: @"无法将 JavaScript 返回值转成 JSON");
        }
        NSData *output = [[encoded toString] dataUsingEncoding:NSUTF8StringEncoding];
        if (!output || output.length >= 12000) {
            return fail(@"JavaScript 输出超过大小限制");
        }
        [[NSFileHandle fileHandleWithStandardOutput] writeData:output];
        return 0;
    }
}
