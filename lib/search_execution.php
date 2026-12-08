<?php
require_once __DIR__.'/search_guard.php';

/** Execute exactly the selected provider under its request deadline. */
final class search_execution {
    public static function run(object $scraper, array $get, string $page): array {
        $method = $page === 'images' ? 'image' : 'web';
        if (($get['scraper'] ?? '') === 'google' && method_exists($scraper, 'set_request_deadline')) {
            $scraper->set_request_deadline(hrtime(true) + 12000000000);
        }
        return search_guard::run($scraper, $method, $get);
    }
}
