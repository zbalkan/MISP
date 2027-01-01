<?php
/**
 * Experiment only: exercise the unmodified MISP 3.0 Job API against a fresh
 * disposable database and dedicated Redis service. Never execute queued jobs.
 */
if (getenv('GITHUB_ACTIONS') !== 'true' || getenv('MISP_RETENTION_QUEUE_EXPERIMENT') !== '1') {
    throw new RuntimeException('This experiment requires disposable GitHub Actions services.');
}
require_once __DIR__ . '/../app/Test/OracleBootstrap.php';
App::uses('ClassRegistry', 'Utility');

function check($condition, $message)
{
    if (!$condition) {
        throw new RuntimeException($message);
    }
}

$job = ClassRegistry::init('Job');
$pdo = $job->getDataSource()->getConnection();
check($pdo->query('SELECT DATABASE()')->fetchColumn() === 'retention_test', 'Wrong database.');
check(Configure::read('SimpleBackgroundJobs.redis_namespace') === 'retention_queue_probe', 'Wrong Redis namespace.');
check((int)Configure::read('SimpleBackgroundJobs.redis_port') === (int)getenv('PROBE_REDIS_PORT'), 'Wrong Redis port.');
$queue = $job->getBackgroundJobsTool();
$q = BackgroundJobsTool::DEFAULT_QUEUE;
$type = 'retention queue probe';
$input = 'enforceLogRetention';
$command = BackgroundJobsTool::CMD_ADMIN;
$create = static function () use ($job, $type, $input) {
    return $job->createJob('SYSTEM', Job::WORKER_DEFAULT, $type, $input, 'Queue API experiment');
};
$once = static function () use ($job, $type, $input, $q, $command) {
    return $job->enqueueOnce('SYSTEM', Job::WORKER_DEFAULT, $type, $input, 'Queue API experiment', $q, $command, [$input]);
};
$row = static function ($id) use ($job) {
    return $job->find('first', ['conditions' => ['Job.id' => $id], 'recursive' => -1])['Job'];
};
$ids = [];
check($queue->getQueueSize($q) === 0, 'Expected empty experimental queue.');
check($job->pendingJob($type, $input) === null, 'Expected no pending experimental job.');

try {
    // A row saved before the worker was successfully queued is recoverable.
    $id = $create();
    $ids[] = $id;
    check($once() === [$id, true], 'Did not recover unqueued row.');
    $queued = $queue->findQueuedJob($q, $id);
    check($queued !== null && $queued->args() === [$input, $id], 'Missing queued command or job ID.');
    $processId = $queued->id();
    check($row($id)['process_id'] === $processId, 'Process ID was not stored.');
    echo "PASS: interrupted before enqueue; reused row and submitted command.\n";

    check($once() === [$id, false] && $queue->getQueueSize($q) === 1, 'Duplicate queued job.');
    echo "PASS: pending queued job reused without duplication.\n";

    // Model a producer interrupted after Redis accepted the job, before
    // persisting its process ID. Redis and DB are real; only the gap is injected.
    $job->id = $id;
    check((bool)$job->saveField('process_id', null), 'Could not simulate missing process ID.');
    check($once() === [$id, false] && $queue->getQueueSize($q) === 1, 'Duplicate after lost process ID.');
    check($row($id)['process_id'] === $processId, 'Process ID not recovered from Redis.');
    echo "PASS: missing process ID recovered from the real queue.\n";

    // The real dequeue uses BLPOP. No child is started; publish the same
    // running marker as StartWorkerShell, then remove it as after expiry.
    $popped = $queue->dequeue($q, 1);
    check($popped !== null && $popped->id() === $processId, 'Unexpected dequeued job.');
    $worker = new Worker(['pid' => getmypid(), 'queue' => $q, 'user' => 'ci']);
    $popped->setStatus(BackgroundJob::STATUS_RUNNING);
    $queue->update($popped);
    $queue->markAsRunning($worker, $popped);
    check($queue->findQueuedJob($q, $id) !== null, 'Running marker not visible.');
    check($once() === [$id, false] && $queue->getQueueSize($q) === 0, 'Duplicate running job.');
    echo "PASS: running job reused without duplication.\n";

    $queue->removeFromRunning($worker, $popped);
    check($queue->findQueuedJob($q, $id) === null && $queue->getQueueSize($q) === 0, 'Job still queued or running.');
    check($row($id)['process_id'] === $processId && in_array((int)$row($id)['status'], [0, Job::STATUS_WAITING, Job::STATUS_RUNNING], true), 'Expected stale pending relational row.');
    $result = $once();
    // Characterisation, not a desired-behaviour assertion: report whether the
    // current API recovers, without changing its code or the production scheduler.
    if ($result === [$id, false] && $queue->getQueueSize($q) === 0) {
        echo "OBSERVED: stale process ID suppresses the next submission; no work queued.\n";
    } elseif ($result[1] === true && $queue->getQueueSize($q) === 1) {
        $ids[] = $result[0];
        $queue->dequeue($q, 1);
        echo "OBSERVED: stale process ID recovered.\n";
    } else {
        throw new RuntimeException('Unexpected stale-process outcome: ' . json_encode($result));
    }

    // Existing scheduler behaviour: independent submissions may duplicate
    // pending work, but a stale record cannot suppress the following run.
    $next = $create();
    $ids[] = $next;
    check($next !== $id, 'Expected a separate job ID.');
    $queue->enqueue($q, $command, [$input, $next], true, $next);
    check($queue->findQueuedJob($q, $next) !== null && $queue->getQueueSize($q) === 1, 'Independent submission did not enqueue.');
    check($queue->dequeue($q, 1)->args() === [$input, $next], 'Wrong next command.');
    echo "PASS: existing scheduler submission still queues the next run.\n";
} finally {
    $queue->clearQueue($q);
    if ($ids) {
        $job->deleteAll(['Job.id' => array_unique($ids)], false, false);
    }
}
