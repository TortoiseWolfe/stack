<?php
// Stands in for Nextcloud's lib/base.php in test_share_recordings.php. State is
// the JSON file named by STUB_STATE. The two share lookups and the refusal
// behave as in Talk's RoomShareProvider.

namespace OCP {
    interface IRequest {}
    interface IUser {}
    interface IUserManager {}
}
namespace OCP\Share {
    interface IShare { const TYPE_ROOM = 10; }
    interface IManager {}
}
namespace OCP\Files {
    interface IRootFolder {}
    interface Folder {}
    interface File {}
}
namespace Psr\Log {
    interface LoggerInterface {}
}

namespace {
    function state(): array { return json_decode(file_get_contents(getenv('STUB_STATE')), true); }
    function save(array $s): void { file_put_contents(getenv('STUB_STATE'), json_encode($s)); }

    function shares_of(int $file): array {
        return array_map(
            fn ($row) => new Share($row),
            array_values(array_filter(state()['shares'], fn ($row) => $row['file'] === $file))
        );
    }

    class Share {
        public function __construct(private array $row) {}
        public function getSharedWith() { return $this->row['room']; }
        public function getSharedBy() { return $this->row['by']; }
    }
    class Node implements \OCP\Files\File {
        public function __construct(private int $id) {}
        public function getId() { return $this->id; }
        public function getName() { return "recording-{$this->id}.webm"; }
        public function getMTime() { return time() - 3600; }
    }
    class Dir implements \OCP\Files\Folder {
        public function __construct(private string $name, private array $children) {}
        public function getName() { return $this->name; }
        public function getDirectoryListing() { return $this->children; }
    }
    class Home {
        public function __construct(private array $files) {}
        public function get($path) {
            if ($path !== 'Talk/Recording') { throw new \Exception('not found'); }
            return new Dir('Recording', [new Dir('room1', array_map(fn ($id) => new Node($id), $this->files))]);
        }
    }
    class User implements \OCP\IUser {
        public function __construct(private string $uid) {}
        public function getUID() { return $this->uid; }
    }
    class Room {
        public function getName() { return 'Test room'; }
    }
    class Services {
        public function get(string $class) {
            return match ($class) {
                'OCP\IRequest' => new class { public function setUrlParameters(array $p) {} },
                'OCP\Share\IManager' => new class {
                    // Only the shares this account made itself.
                    public function getSharesBy($uid, $type, $node) {
                        return array_filter(shares_of($node->getId()), fn ($s) => $s->getSharedBy() === $uid);
                    }
                },
                'OCA\Talk\Share\RoomShareProvider' => new class {
                    // Every share of the file, whoever made it.
                    public function getSharesByPath($node) { return shares_of($node->getId()); }
                },
                'OCP\IUserManager' => new class {
                    public function callForSeenUsers(\Closure $fn) {
                        foreach (array_keys(state()['users']) as $uid) { $fn(new User($uid)); }
                    }
                },
                'OCP\Files\IRootFolder' => new class {
                    public function getUserFolder($uid) { return new Home(state()['users'][$uid]); }
                },
                'Psr\Log\LoggerInterface' => new class {
                    public function error($message, array $context = []) {
                        $s = state(); $s['errors']++; save($s);
                    }
                },
                'OCA\Talk\Manager' => new class {
                    public function getRoomByToken($token) { return new Room(); }
                },
                'OCA\Talk\Service\ParticipantService' => new class {
                    public function getParticipant($room, $uid) { return $uid; }
                },
                'OCA\Talk\Service\RecordingService' => new class {
                    public function shareToChat($room, $uid, $file, $time) {
                        $s = state();
                        $s['calls']++;
                        // A real failure, not a duplicate share.
                        if (in_array($file, $s['broken'] ?? [], true)) {
                            save($s);
                            throw new \Exception('Storage unavailable', 500);
                        }
                        $taken = (bool) shares_of($file);
                        if (!$taken) { $s['shares'][] = ['file' => $file, 'room' => 'room1', 'by' => $uid]; }
                        save($s);
                        if ($taken) { throw new \Exception('Already shared', 403); }
                    }
                },
            };
        }
    }
    class OC { public static $server; }
    class OC_App { public static function loadApp($app) {} }
    OC::$server = new Services();
}
