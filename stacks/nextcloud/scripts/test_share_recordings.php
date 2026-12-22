<?php
// Runs share-recordings.php against a stub Nextcloud and counts calls to Talk.
// From the repo root, in a throwaway container:
//   docker run --rm -v "$PWD/stacks/nextcloud/scripts:/s:ro" php:8.3-cli php /s/test_share_recordings.php

$script = $argv[1] ?? __DIR__ . '/share-recordings.php';
$base = '/var/www/html/lib/base.php';
if (file_exists($base)) {
    fwrite(STDERR, "$base exists, run this in a throwaway container\n");
    exit(2);
}
mkdir(dirname($base), 0777, true);
copy(__DIR__ . '/test_share_recordings_stub.php', $base);
$stateFile = tempnam(sys_get_temp_dir(), 'stub');
putenv("STUB_STATE=$stateFile");

function load(): array { global $stateFile; return json_decode(file_get_contents($stateFile), true); }
function store(array $s): void { global $stateFile; file_put_contents($stateFile, json_encode($s)); }
function start(array $users, array $shares = []): void {
    store(['users' => $users, 'shares' => $shares, 'calls' => 0, 'errors' => 0]);
}
// One cycle of recording-share.sh: a fresh PHP process each time.
function cycles(int $n): void {
    global $script;
    while ($n-- > 0) {
        $out = [];
        exec('php ' . escapeshellarg($script) . ' --apply 2>&1', $out, $code);
        if ($code > 1) { echo implode("\n", $out), "\n"; exit(2); }
    }
}

$failed = 0;
function check(string $what, int $calls, int $errors, int $shares): void {
    global $failed;
    $s = load();
    $got = [$s['calls'], $s['errors'], count($s['shares'])];
    $ok = $got === [$calls, $errors, $shares];
    $failed += !$ok;
    printf("%-4s %-48s calls=%d errors=%d shares=%d\n", $ok ? 'ok' : 'FAIL', $what, ...$got);
}

start(['ada' => [1]]);
cycles(5);
check('not shared yet: shared once, 5 cycles', 1, 0, 1);

start(['ada' => [1]]);
$s = load();
$s['broken'] = [1];
store($s);
cycles(3);
check('real sharing error reaches the log, 3 cycles', 3, 3, 0);
$s = load();
$s['broken'] = [];
store($s);
cycles(1);
check('error clears, recording gets shared', 4, 3, 1);

start(['ada' => [1], 'bo' => [1]]);
cycles(5);
check('two accounts see one recording, 5 cycles', 1, 0, 1);

start(['ada' => [1]], [['file' => 1, 'room' => 'room1', 'by' => 'bo']]);
cycles(5);
check('already shared by another account, 5 cycles', 0, 0, 1);

start(['ada' => [1], 'bo' => [1]]);
cycles(5);
$s = load();
$s['users']['ada'][] = 2;
store($s);
cycles(1);
check('new recording, shared on the next cycle', 2, 0, 2);

start(['ada' => [1]]);
cycles(1);
$s = load();
$s['shares'] = [];
store($s);
cycles(1);
check('share removed, comes back on the next cycle', 2, 0, 1);

exit($failed ? 1 : 0);
