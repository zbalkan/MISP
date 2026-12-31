<?php
// Qualification only; use the disposable database from the real upgrade test.
if (getenv('MISP_RETENTION_UPGRADE_TEST') !== '1') {
    throw new RuntimeException('A disposable retention_test database is required.');
}
require_once __DIR__ . '/../app/Test/OracleBootstrap.php';
App::uses('ClassRegistry', 'Utility');
$model = ClassRegistry::init('AuditLog');
$db = $model->getDataSource();
$pdo = $db->getConnection();
if ($pdo->query($db instanceof Mysql ? 'SELECT DATABASE()' : 'SELECT current_database()')->fetchColumn() !== 'retention_test') {
    throw new RuntimeException('Refusing to modify any database other than retention_test.');
}

$cutoff = (new DateTimeImmutable('today'))->modify('-30 days');
$old = $cutoff->modify('-1 day')->format('Y-m-d H:i:s');
$boundary = $cutoff->format('Y-m-d H:i:s');
$check = $pdo->prepare('SELECT COUNT(*) FROM audit_logs WHERE created < ?');
$check->execute([$boundary]);
if ((int)$check->fetchColumn() !== 0) {
    throw new RuntimeException('Expected no pre-existing expired rows.');
}
$check->closeCursor();
$count = 1000000;
$batch = 500;
$expired = intdiv($count, 5);
$start = hrtime(true);
$insert = $pdo->prepare("INSERT INTO audit_logs (created, user_id, org_id, request_type, action, model, model_id, model_title) VALUES " .
    implode(',', array_fill(0, $batch, "(?, 0, 0, 2, 'add', 'RetentionScaleCI', ?, ?)")));
$payload = str_repeat('x', 128);
try {
    for ($i = 0; $i < $count; $i += $batch) {
        $parameters = [];
        for ($j = $i; $j < $i + $batch; $j++) {
            $parameters[] = $j % 5 === 0 ? $old : $boundary;
            $parameters[] = $j + 1;
            $parameters[] = $payload;
        }
        $insert->execute($parameters);
    }
    $seedSeconds = (hrtime(true) - $start) / 1e9;
    $start = hrtime(true);
    $deleted = $model->enforceRetention(30);
    $deleteSeconds = (hrtime(true) - $start) / 1e9;
    $remaining = (int)$pdo->query("SELECT COUNT(*) FROM audit_logs WHERE model = 'RetentionScaleCI'")->fetchColumn();
    $incorrect = (int)$pdo->query("SELECT COUNT(*) FROM audit_logs WHERE model = 'RetentionScaleCI' AND MOD(model_id - 1, 5) = 0")->fetchColumn();
    if ($deleted !== $expired || $remaining !== $count - $expired || $incorrect !== 0 || $model->enforceRetention(30) !== 0) {
        throw new RuntimeException("Unexpected scale-test outcome: deleted=$deleted remaining=$remaining expired_remaining=$incorrect");
    }
    printf("Scale qualification: %d inserted in %.3f s, %d expired deleted in %.3f s (%.0f rows/s), %d retained, PHP peak %.1f MiB.\n",
        $count, $seedSeconds, $deleted, $deleteSeconds, $deleted / max($deleteSeconds, 0.001), $remaining, memory_get_peak_usage(true) / 1048576);
} finally {
    $pdo->exec("DELETE FROM audit_logs WHERE model = 'RetentionScaleCI'");
}
