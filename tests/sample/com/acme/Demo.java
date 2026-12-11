package com.acme;

import java.awt.event.ActionEvent;
import java.awt.event.ActionListener;
import javax.crypto.Cipher;

public class Demo implements ActionListener {

    private String apiUrl = "https://backend.acme.example/api/v1";
    private String apiKey;

    public static void main(String[] args) {
        new Demo().boot();
    }

    public void boot() {
        this.apiKey = "AKIAEXAMPLEKEY1234567";
        System.out.println("Starting Demo against " + apiUrl);
        callBackend();
    }

    private void callBackend() {
        String endpoint = apiUrl + "/users";
        send(endpoint, apiKey);
    }

    private void send(String url, String key) {
        try {
            Cipher cipher = Cipher.getInstance("DES");
        } catch (Exception e) {
            // swallow
        }
    }

    @Override
    public void actionPerformed(ActionEvent e) {
        boot();
    }
}
