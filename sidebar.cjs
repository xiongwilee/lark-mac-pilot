// Read only the project-order key from a disposable snapshot. Never lock
// Claude's live Chromium database or replay its journal in place.
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const {ClassicLevel} = require(path.join(os.homedir(), '.mac-pilot/sidebar/node_modules/classic-level'))

async function main() {
  const src = path.join(os.homedir(), 'Library/Application Support/Claude/Local Storage/leveldb')
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'pilot-sidebar-'))
  try {
    for (const file of fs.readdirSync(src)) {
      if (/^(CURRENT|MANIFEST-\d+|\d+\.(ldb|log))$/.test(file)) {
        fs.copyFileSync(path.join(src, file), path.join(tmp, file))
      }
    }
    const db = new ClassicLevel(tmp, {valueEncoding:'buffer', createIfMissing:false})
    try {
      const prefix = '_https://claude.ai\x00\x01LSS-persisted.code-projects-order.'
      const v = await db.get(prefix + process.argv[2])
      if (v) {
        const entry = JSON.parse(v.subarray(1).toString(v[0] === 0 ? 'utf16le' : 'latin1'))
        if (Array.isArray(entry.value)) console.log(JSON.stringify(entry.value))
      }
    } finally { await db.close() }
  } finally { fs.rmSync(tmp, {recursive:true, force:true}) }
}
main().catch(() => process.exitCode = 1)
