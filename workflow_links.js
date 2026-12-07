// Repair only Markdown link syntax in text that is rendered to a user.
// The URL body can contain workflow variables and must survive byte for byte.
function repairWorkflowMarkdownLinks(text) {
    if (typeof text !== 'string' || !/\][(（\\]/.test(text)) return {text, repairs:0};
    const lines = text.split('\n');
    const quotePrefix = /^(?: {0,3}>[ \t]?)+/;
    const fenceLine = /^ {0,3}(`{3,}|~{3,})([^\r\n]*)\r?$/;
    const tokens = /<!--|-->|`+|\[(?:\\[^\r\n]|[^\[\]\\\r\n]){1,1024}\](\\?\(|（)/g;
    const urlStart = /^(?:https?(?::|\\:|：)\/\/(?:\[[a-f0-9:.]+\]|[a-z0-9][a-z0-9._-]*)(?=$|[:/?#)）\\>])|\/(?![/\\])[^\s<>])/i;
    let fence = null;
    let code = 0;
    let comment = false;
    let repairs = 0;

    function closeLink(line, start, angle) {
        let depth = 0;
        let fullwidthDepth = 0;
        let alternate = null;
        for (let i = start; i < line.length; i++) {
            const char = line[i];
            if (/\s/.test(char) || char === '<' ||
                (char === '[' && alternate && /^\[[^\[\]\r\n]{1,1024}\][(（\\]/.test(line.slice(i)))) {
                return /^[ \t]+["']/.test(line.slice(i)) ? null : alternate;
            }
            if (angle && char === '>') {
                const closing = /^(?:\)|）|\\\))/.exec(line.slice(i + 1));
                return closing && {end:i + 1 + closing[0].length, urlEnd:i, closing:closing[0]};
            }
            if (angle) continue;
            if (char === '\\') {
                if (!alternate && line[i + 1] === ')' && depth === 0 && /^(?:$|[\s.,，。！？；、\[])/.test(line.slice(i + 2))) {
                    alternate = {end:i + 2, urlEnd:i, closing:'\\)'};
                }
                i++;
            } else if (char === '(') depth++;
            else if (char === '（') fullwidthDepth++;
            else if (char === ')') {
                if (depth === 0) return {end:i + 1, urlEnd:i, closing:char};
                depth--;
            } else if (char === '）') {
                if (fullwidthDepth) fullwidthDepth--;
                else if (!alternate && depth === 0 && /^(?:$|[\s.,，。！？；、\[])/.test(line.slice(i + 1))) {
                    alternate = {end:i + 1, urlEnd:i, closing:char};
                }
            }
        }
        return alternate;
    }

    const result = lines.map(line => {
        const prefix = line.match(quotePrefix);
        const quoteDepth = prefix ? prefix[0].split('>').length - 1 : 0;
        const body = prefix ? line.slice(prefix[0].length) : line;
        const marker = body.match(fenceLine);
        if (fence && quoteDepth < fence.quoteDepth) fence = null;
        if (fence) {
            if (quoteDepth === fence.quoteDepth && marker && marker[1][0] === fence.marker[0] &&
                marker[1].length >= fence.marker.length && !marker[2].trim()) fence = null;
            return line;
        }
        if (!comment && marker && (marker[1][0] === '~' || !marker[2].includes('`'))) {
            fence = {marker:marker[1],quoteDepth};
            code = 0;
            return line;
        }
        if (!line.trim()) code = 0;
        if (!comment && !code && /^(?: {4}|\t)/.test(body)) return line;
        tokens.lastIndex = 0;
        let from = 0;
        const parts = [];
        let token;
        while ((token = tokens.exec(line))) {
            const value = token[0];
            if (comment) {
                if (value === '-->') comment = false;
                continue;
            }
            if (value[0] === '`') {
                if (code) {
                    if (value.length === code) code = 0;
                } else if (!/(?:^|[^\\])(?:\\\\)*\\$/.test(line.slice(0, token.index))) code = value.length;
                continue;
            }
            if (!code && value === '<!--') {
                comment = true;
                continue;
            }
            if (code || !token[1] || /(?:^|[^\\])(?:\\\\)*\\$/.test(line.slice(0, token.index))) continue;
            const angle = line[tokens.lastIndex] === '<';
            const start = tokens.lastIndex + (angle ? 1 : 0);
            if (!urlStart.test(line.slice(start))) continue;
            const close = closeLink(line, start, angle);
            if (!close || close.urlEnd === start) continue;
            const url = line.slice(start, close.urlEnd);
            const repairedUrl = url.replace(/^(https?)(?:\\:|：)(\/\/)/i, '$1:$2');
            if (token[1] === '(' && close.closing === ')' && repairedUrl === url) continue;
            parts.push(line.slice(from, token.index), value.slice(0, -token[1].length),
                       angle ? '(<' + repairedUrl + '>)' : '(' + repairedUrl + ')');
            from = tokens.lastIndex = close.end;
            repairs++;
        }
        return parts.join('') + line.slice(from);
    });
    return {text:result.join('\n'), repairs};
}
